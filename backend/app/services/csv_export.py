"""Stream filtered export rows from a consistent database snapshot."""
import csv
import io
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastapi import Response
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PAGE_SIZE = 500
CSV_RESPONSE: dict[int | str, dict[str, Any]] = {200: {"content": {"text/csv": {"schema": {"type": "string"}}}}}


def _row(values: Sequence[object]) -> str:
    buf = io.StringIO(newline="")
    csv.writer(buf).writerow([
        "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
        else value for value in values
    ])
    return buf.getvalue()


def stream[T](
    session: AsyncSession, filename: str, headers: list[str],
    page: Callable[[AsyncSession, Response, int], Awaitable[Sequence[T]]],
    values: Callable[[T], Sequence[object]],
) -> StreamingResponse:
    factory = async_sessionmaker(session.bind, expire_on_commit=False, autoflush=False)

    async def content():
        yield ("\ufeff" + _row(headers)).encode()
        async with factory() as reader:
            if reader.get_bind().dialect.name == "postgresql":
                await reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            response = Response()
            offset = 0
            while True:
                rows = await page(reader, response, offset)
                if rows:
                    yield "".join(_row(values(row)) for row in rows).encode()
                if len(rows) < PAGE_SIZE:
                    break
                offset += len(rows)

    return StreamingResponse(content(), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})
