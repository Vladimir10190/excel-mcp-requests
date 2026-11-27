import json
import os
import re
from functools import lru_cache
from typing import Literal

import httpx
import pymorphy3
from pydantic import BaseModel, ValidationError

from excel_gateway import STATUSES

SYSTEM = """
Ты агент мастерской. Определи одно действие по последнему сообщению пользователя.
Для действий доступны Excel MCP read_range (чтение) и write_range (запись).
Выбери action:
add — пользователь просит создать заявку. Клиент и проблема обязательны для write_range;
когда чего-то не хватает, верни add и пустое поле. Клиента приводи к именительному падежу.
status — пользователь просит изменить статус. Укажи ID (если введён) или имя клиента,
и новый статус. Агент сначала вызовет read_range, затем попросит подтверждение.
list — пользователь просит показать заявки через read_range. Укажи запрошенный статус,
или оставь его пустым, если нужны все заявки.
ask — другие запросы. Кратко сообщи, что можно сделать с заявками, в поле question.

Статусы: «Новый», «В работе», «Готово». Пиши статус как в списке, если смысл совпадает,
иначе передай запрошенный статус как есть. Не выдумывай ID, клиента или проблему.
Если есть черновик и новое сообщение отвечает на уточнение, дополни черновик;
если пользователь дал самостоятельную новую команду, выполняй её.
Заполняй все поля JSON. Для неприменимых текстовых полей используй "", для ID — 0.

«Добавь заявку от Анны Смирновой: ноутбук сильно тормозит»:
{"action":"add","client":"Анна Смирнова","problem":"ноутбук сильно тормозит","request_id":0,"status":"","question":""}
«Измени статус заявки Анны Смирновой на В работе»:
{"action":"status","client":"Анна Смирнова","problem":"","request_id":0,"status":"В работе","question":""}
«Измени статус заявки №999 на Готово»:
{"action":"status","client":"","problem":"","request_id":999,"status":"Готово","question":""}
«Какие заявки сейчас в работе?»:
{"action":"list","client":"","problem":"","request_id":0,"status":"В работе","question":""}
«Добавь новую заявку от Дмитрия»:
{"action":"add","client":"Дмитрий","problem":"","request_id":0,"status":"","question":""}
""".strip()


class Intent(BaseModel):
    action: Literal["add", "status", "list", "ask"]
    client: str
    problem: str
    request_id: int
    status: str
    question: str


class ModelError(Exception):
    pass


class Model:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http
        self.base_url = os.getenv("LLM_BASE_URL", "http://127.0.0.1:8766/v1").rstrip("/")
        self.name = os.getenv("LLM_MODEL", "qwen3-1.7b")
        key = os.getenv("LLM_API_KEY")
        self.headers = {"Authorization": f"Bearer {key}"} if key else {}
        self.json_mode = os.getenv("LLM_JSON_MODE", "schema")

    async def interpret(self, message: str, draft: dict | None):
        system = SYSTEM
        if draft:
            system += "\nНезавершённый черновик добавления: " + json.dumps(draft, ensure_ascii=False)
        payload = {
            "model": self.name,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": message}],
            "temperature": 0,
            "max_tokens": 350,
        }
        if self.json_mode == "schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "ticket_intent", "strict": True, "schema": Intent.model_json_schema()
                                | {"additionalProperties": False}},
            }
        else:
            payload["response_format"] = {"type": "json_object"}
        try:
            response = await self.http.post(
                f"{self.base_url}/chat/completions", json=payload, headers=self.headers
            )
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
            return Intent.model_validate_json(content)
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"Модель вернула HTTP {exc.response.status_code}. Проверьте её настройки.") from exc
        except httpx.HTTPError as exc:
            raise ModelError("Модель недоступна. Проверьте запуск и повторите команду.") from exc
        except (ValidationError, TypeError, ValueError, KeyError, IndexError) as exc:
            raise ModelError("Модель не разобрала команду. Попробуйте сформулировать её иначе.") from exc


def normalize(value: str):
    return " ".join(value.casefold().replace("ё", "е").split())


def canonical_status(value: str):
    normalized = normalize(value.strip().strip('«»„“”"\''))
    return next((status for status in STATUSES if normalize(status) == normalized), None)


@lru_cache(maxsize=1)
def morphology():
    return pymorphy3.MorphAnalyzer()


@lru_cache(maxsize=512)
def word_forms(value: str):
    return {value, *(normalize(form) for form in morphology().normal_forms(value))}


def client_matches(query: str, name: str):
    wanted = re.findall(r"[\w-]+", normalize(query))
    actual = re.findall(r"[\w-]+", normalize(name))
    if not wanted or len(wanted) > len(actual):
        return False
    return any(
        all(word_forms(a) & word_forms(b) for a, b in zip(wanted, actual[offset:]))
        for offset in range(len(actual) - len(wanted) + 1)
    )


def safe_cell_text(value: str, limit: int):
    value = " ".join(value.split())
    # write_range interprets a leading equals sign as a formula and bare ISO strings as dates.
    if (not value or len(value) > limit or value.startswith("=")
            or re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", value)):
        return ""
    return value
