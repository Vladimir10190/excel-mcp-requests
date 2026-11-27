import json
import re
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SHEET = "Заявки"
HEADERS = ["ID", "Клиент", "Проблема", "Статус"]
STATUSES = ("Новый", "В работе", "Готово")
MAX_EXCEL_ID = 999_999_999_999_999


class ExcelError(Exception):
    pass


@dataclass(frozen=True)
class Ticket:
    id: int
    client: str
    problem: str
    status: str
    row: int

    def public(self):
        record = asdict(self)
        del record["row"]
        return record


@asynccontextmanager
async def excel_session(folder: Path, areas: str = "data"):
    args = ["-X", "utf8", "-m", "excel_mcp", "stdio", "--allow-dir", str(folder), "--tools", areas]
    params = StdioServerParameters(
        command=sys.executable,
        args=args,
        cwd=str(folder),
        env={"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=20) as session:
            await session.initialize()
            yield session


class Excel:
    def __init__(self, session, filename: str, trace: list):
        self.session = session
        self.filename = filename
        self.trace = trace

    async def call(self, name: str, **parameters):
        args = {"path": self.filename, "sheet": SHEET, **parameters}
        step = {"type": "mcp", "name": name, "parameters": args}
        self.trace.append(step)
        start = monotonic()
        try:
            response = await self.session.call_tool(name, arguments=args)
            result = response.structured_content
            if result is None:
                blocks = [block.text for block in response.content if block.type == "text"]
                try:
                    result = json.loads(blocks[0]) if len(blocks) == 1 else blocks
                except json.JSONDecodeError:
                    result = blocks[0]
            step["result"] = result
            if response.is_error or not isinstance(result, dict):
                raise ExcelError("Excel MCP вернул ошибку. Подробности есть в журнале.")
            return result
        except ExcelError:
            step["error"] = True
            raise
        except Exception as exc:
            step["result"] = {"error": str(exc)}
            step["error"] = True
            raise ExcelError("Связь с Excel MCP прервалась. Обновите таблицу перед повтором.") from exc
        finally:
            step["ms"] = round((monotonic() - start) * 1000)

    async def read_rows(self, cell_range: str):
        visited = set()
        while cell_range:
            if cell_range in visited:
                raise ExcelError("Excel MCP повторил страницу чтения.")
            visited.add(cell_range)
            page = await self.call("read_range", range=cell_range, max_cells=400)
            address = page.get("range", "")
            match = re.match(r"^\$?[A-Z]+\$?(\d+)", address)
            rows = page.get("values")
            if not match or not isinstance(rows, list):
                raise ExcelError("Excel MCP вернул неожиданный формат строк.")
            for offset, cells in enumerate(rows):
                yield int(match[1]) + offset, cells
            cell_range = page.get("next_range")

    async def tickets(self):
        tickets = []
        ids = set()
        header_found = False
        occupied_row = 1
        async for number, cells in self.read_rows("A:D"):
            if number == 1:
                if cells != HEADERS:
                    raise ExcelError("В A1:D1 ожидаются заголовки ID, Клиент, Проблема, Статус.")
                header_found = True
                continue
            if all(cell is None or cell == "" for cell in cells):
                continue
            occupied_row = number
            if len(cells) != 4:
                raise ExcelError(f"У строки {number} неверное количество полей.")
            id_value, client, problem, status = cells
            if str(id_value).isascii() and str(id_value).isdecimal() and len(str(id_value)) <= 15:
                ticket_id = int(id_value)
            else:
                ticket_id = 0
            if not 0 < ticket_id <= MAX_EXCEL_ID or ticket_id in ids:
                raise ExcelError(f"В строке {number} недопустимый или повторяющийся ID.")
            if not (isinstance(client, str) and client.strip() and isinstance(problem, str)
                    and problem.strip() and status in STATUSES):
                raise ExcelError(f"Проверьте клиента, проблему и статус в строке {number}.")
            ids.add(ticket_id)
            tickets.append(Ticket(ticket_id, client, problem, status, number))
        if not header_found:
            raise ExcelError("На листе «Заявки» отсутствуют заголовки.")
        return tickets, occupied_row

    async def append(self, client: str, problem: str):
        tickets, last_row = await self.tickets()
        next_id = max((ticket.id for ticket in tickets), default=100) + 1
        if next_id > MAX_EXCEL_ID or last_row >= 1_048_576:
            raise ExcelError("В книге достигнут предел ID или количества строк.")
        ticket = Ticket(next_id, client, problem, "Новый", last_row + 1)
        await self.call("write_range", at=f"A{ticket.row}", rows=[[next_id, client, problem, ticket.status]])
        await self.verify(ticket)
        return ticket

    async def set_status(self, ticket: Ticket, status: str):
        updated = Ticket(ticket.id, ticket.client, ticket.problem, status, ticket.row)
        await self.call("write_range", at=f"D{ticket.row}", rows=[[status]])
        await self.verify(updated)
        return updated

    async def verify(self, ticket: Ticket):
        address = f"A{ticket.row}:D{ticket.row}"
        try:
            rows = [cells async for _, cells in self.read_rows(address)]
        except ExcelError as exc:
            raise ExcelError("Excel принял запись, но проверка не прошла. Обновите таблицу перед повтором.") from exc
        if rows != [[ticket.id, ticket.client, ticket.problem, ticket.status]] and rows != [
            [str(ticket.id), ticket.client, ticket.problem, ticket.status]
        ]:
            raise ExcelError("Проверка записи обнаружила расхождение. Обновите таблицу перед повтором.")
