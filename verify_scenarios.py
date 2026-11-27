"""Run the assigned scenarios with a real model and Excel MCP on a disposable workbook."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from excel_gateway import HEADERS, SHEET, Excel, excel_session

ROOT = Path(__file__).resolve().parent
ANNA = {"id": 104, "client": "Анна Смирнова", "problem": "ноутбук сильно тормозит", "status": "Новый"}


async def create_fixture(folder: Path):
    async with excel_session(folder, "data,workbooks") as mcp:
        result = await mcp.call_tool("create_workbook", arguments={"path": "requests.xlsx", "sheets": [SHEET]})
        assert not result.is_error, result
        await Excel(mcp, "requests.xlsx", []).call("write_range", at="A1", rows=[
            HEADERS,
            [101, "Иван Петров", "Ноутбук не включается", "Новый"],
            [102, "Мария Соколова", "Принтер не печатает", "В работе"],
            [103, "Олег Иванов", "Мерцает монитор", "Готово"],
        ])


def tools(data):
    return [step["name"] for step in data["trace"] if step["type"] == "mcp"]


def exercise(client):
    evidence = []

    def request(path, payload=None):
        response = client.get(path) if payload is None else client.post(path, json=payload)
        response.raise_for_status()
        data = response.json()
        assert not data.get("error"), data
        evidence.append(data)
        print(data["reply"], "·", " → ".join(tools(data)) or "0 вызовов MCP", flush=True)
        return data

    def chat(message):
        return request("/api/chat", {"message": message})

    initial = request("/api/tickets")["tickets"]
    assert [ticket["id"] for ticket in initial] == [101, 102, 103]

    added = chat("Добавь заявку от Анны Смирновой: ноутбук сильно тормозит")
    assert added["changed"] == ANNA, added
    assert tools(added) == ["read_range", "write_range", "read_range"]

    change = chat("Измени статус заявки Анны Смирновой на «В работе»")
    assert change["pending"]["ticket"] == ANNA and change["pending"]["status"] == "В работе", change
    assert tools(change) == ["read_range"]
    assert request("/api/tickets")["tickets"] == [*initial, ANNA]

    confirmed = request("/api/decision", {"action": "confirm", "token": change["pending"]["token"]})
    updated = {**ANNA, "status": "В работе"}
    assert confirmed["changed"] == updated, confirmed
    assert tools(confirmed) == ["read_range", "write_range", "read_range"]
    write = next(step for step in confirmed["trace"] if step.get("name") == "write_range")
    assert write["parameters"]["at"] == "D5" and write["parameters"]["rows"] == [["В работе"]]

    filtered = chat("Покажи все заявки со статусом «В работе»")
    assert filtered["matches"] == [initial[1], updated], filtered
    assert tools(filtered) == ["read_range"]

    missing = chat("Измени статус заявки №999 на «Готово»")
    assert "№999 не найдена" in missing["reply"] and tools(missing) == ["read_range"], missing

    clarification = chat("Добавь новую заявку от Дмитрия")
    assert "Дмитрий" in clarification["reply"] and "проблема" in clarification["reply"], clarification
    assert tools(clarification) == [], clarification

    final = request("/api/tickets")["tickets"]
    assert final == [*initial, updated], final
    return evidence


def main():
    runtime = ROOT / ".runtime"
    runtime.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="scenario-", dir=runtime) as temporary:
        folder = Path(temporary)
        asyncio.run(create_fixture(folder))
        os.environ["TICKETS_WORKBOOK"] = str(folder / "requests.xlsx")
        from app import app

        with TestClient(app) as client:
            assert client.get("/").status_code == 200
            evidence = exercise(client)
    target = runtime / "scenario-results.json"
    target.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Все сценарии пройдены. Журнал: {target}")


if __name__ == "__main__":
    main()
