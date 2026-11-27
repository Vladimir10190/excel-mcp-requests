import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Literal

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agent import Model, ModelError, canonical_status, client_matches, normalize, safe_cell_text
from excel_gateway import Excel, ExcelError, STATUSES, Ticket, excel_session

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
WORKBOOK = Path(os.getenv("TICKETS_WORKBOOK", ROOT / "requests.xlsx")).resolve()


@dataclass(frozen=True)
class Pending:
    ticket: Ticket
    status: str
    token: str = field(default_factory=lambda: secrets.token_urlsafe(16))

    def public(self):
        return {"ticket": self.ticket.public(), "status": self.status, "token": self.token}


@dataclass
class Chat:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: Pending | None = None
    draft: dict | None = None
    last_active: float = field(default_factory=monotonic)


class Command(BaseModel):
    message: str = Field(min_length=1, max_length=1500)


class Decision(BaseModel):
    token: str = Field(min_length=1, max_length=128)
    action: Literal["confirm", "cancel"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with excel_session(WORKBOOK.parent) as mcp:
        available = {tool.name for tool in (await mcp.list_tools()).tools}
        if not {"read_range", "write_range"} <= available:
            raise RuntimeError("Excel MCP must expose read_range and write_range")
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5)) as http:
            app.state.mcp = mcp
            app.state.model = Model(http)
            app.state.chats = {}
            app.state.excel_lock = asyncio.Lock()
            yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def get_chat(request: Request, response: Response):
    chats = request.app.state.chats
    now = monotonic()
    for key, chat in list(chats.items()):
        if now - chat.last_active > 3600 and not chat.lock.locked():
            del chats[key]
    token = request.cookies.get("tickets_chat", "")
    if token not in chats:
        token = secrets.token_urlsafe(24)
        chats[token] = Chat()
        response.set_cookie("tickets_chat", token, httponly=True, samesite="strict", max_age=3600)
    chat = chats[token]
    chat.last_active = now
    return chat


def answer(trace: list, text: str, **fields):
    trace.append({"type": "reply", "text": text})
    return {"reply": text, "trace": trace, **fields}


@app.get("/")
async def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/tickets")
async def get_tickets(request: Request):
    trace = [{"type": "input", "text": "Обновить таблицу"}]
    excel = Excel(request.app.state.mcp, WORKBOOK.name, trace)
    try:
        async with request.app.state.excel_lock:
            rows, _ = await excel.tickets()
        return answer(trace, f"В книге заявок: {len(rows)}.", tickets=[row.public() for row in rows])
    except ExcelError as exc:
        return JSONResponse(answer(trace, str(exc), error=True), status_code=502)


@app.post("/api/chat")
async def chat_command(request: Request, response: Response, command: Command):
    chat = get_chat(request, response)
    message = command.message.strip()
    trace = [{"type": "input", "text": message}]
    excel = Excel(request.app.state.mcp, WORKBOOK.name, trace)
    async with chat.lock:
        try:
            reply = normalize(message).rstrip(".!")
            if chat.pending and reply in {"да", "подтверждаю", "подтвердить"}:
                return await decide(chat, request, excel, trace, "confirm", chat.pending.token)
            if chat.pending and reply in {"нет", "отмена", "отменить"}:
                return await decide(chat, request, excel, trace, "cancel", chat.pending.token)
            chat.pending = None
            if not message:
                return answer(trace, "Введите команду.")
            intent = await request.app.state.model.interpret(message, chat.draft)
            trace.append({"type": "agent", "model": request.app.state.model.name,
                          "decision": intent.model_dump()})
            if intent.action == "ask":
                return answer(trace, intent.question or "Могу добавить заявку, изменить её статус или показать список.")
            if intent.action != "add":
                chat.draft = None
            if intent.action == "add":
                client = safe_cell_text(intent.client, 120)
                problem = safe_cell_text(intent.problem, 500)
                if not client or not problem:
                    chat.draft = {"client": client, "problem": problem}
                    if not client and not problem:
                        return answer(trace, "Укажите имя клиента и опишите проблему.")
                    if not client:
                        return answer(trace, "Как зовут клиента? Укажите имя обычным текстом.")
                    return answer(trace, f"Какая проблема возникла у клиента «{client}»?")
                chat.draft = None
                async with request.app.state.excel_lock:
                    ticket = await excel.append(client, problem)
                return answer(trace, f"Заявка №{ticket.id} добавлена. Клиент: {client}. Статус: «Новый».",
                              changed=ticket.public())
            if intent.action == "list":
                status = canonical_status(intent.status)
                if intent.status.strip() and not status:
                    return answer(trace, "Уточните статус. Доступны «Новый», «В работе» и «Готово».")
                async with request.app.state.excel_lock:
                    rows, _ = await excel.tickets()
                selected = [row.public() for row in rows if status is None or row.status == status]
                label = f" со статусом «{status}»" if status else ""
                return answer(trace, f"Найдено заявок{label}: {len(selected)}.", matches=selected)
            if not intent.client.strip() and intent.request_id <= 0:
                return answer(trace, "Укажите номер заявки или имя клиента.")
            status = canonical_status(intent.status)
            if not status:
                return answer(trace, "На какой статус изменить? Доступны «Новый», «В работе» и «Готово».")
            async with request.app.state.excel_lock:
                rows, _ = await excel.tickets()
            if intent.request_id > 0:
                matches = [row for row in rows if row.id == intent.request_id]
                missing = f"Заявка №{intent.request_id} не найдена."
            else:
                matches = [row for row in rows if client_matches(intent.client, row.client)]
                missing = f"Заявка клиента «{intent.client.strip()}» не найдена."
            if not matches:
                return answer(trace, missing)
            if len(matches) > 1:
                return answer(trace, "Найдено несколько заявок. Укажите номер нужной.",
                              matches=[row.public() for row in matches])
            ticket = matches[0]
            if ticket.status == status:
                return answer(trace, f"У заявки №{ticket.id} уже статус «{status}».")
            chat.pending = Pending(ticket, status)
            return answer(trace, f"Изменить статус заявки №{ticket.id} ({ticket.client}, "
                          f"«{ticket.problem}») с «{ticket.status}» на «{status}»?",
                          pending=chat.pending.public())
        except (ExcelError, ModelError) as exc:
            return answer(trace, str(exc), error=True)


@app.post("/api/decision")
async def chat_decision(request: Request, response: Response, decision: Decision):
    chat = get_chat(request, response)
    trace = [{"type": "input", "text": "Подтвердить изменение" if decision.action == "confirm" else "Отменить изменение"}]
    excel = Excel(request.app.state.mcp, WORKBOOK.name, trace)
    async with chat.lock:
        try:
            return await decide(chat, request, excel, trace, decision.action, decision.token)
        except ExcelError as exc:
            return answer(trace, str(exc), error=True)


async def decide(chat: Chat, request: Request, excel: Excel, trace: list, action: str, token: str):
    pending = chat.pending
    if pending is None or not secrets.compare_digest(token, pending.token):
        return answer(trace, "Это подтверждение устарело. Отправьте команду изменения снова.",
                      pending=pending.public() if pending else None)
    chat.pending = None
    if action == "cancel":
        return answer(trace, "Изменение отменено.")
    trace.append({"type": "agent", "decision": {"action": "confirm_status", "request_id": pending.ticket.id}})
    async with request.app.state.excel_lock:
        rows, _ = await excel.tickets()
        current = next((row for row in rows if row.id == pending.ticket.id), None)
        if current is None or current.public() != pending.ticket.public():
            return answer(trace, "Заявка изменилась после запроса. Обновите таблицу и отправьте команду снова.")
        updated = await excel.set_status(current, pending.status)
    return answer(trace, f"Статус заявки №{updated.id} изменён на «{updated.status}». "
                  "Запись проверена в Excel.", changed=updated.public())
