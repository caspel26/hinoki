"""Export building blocks: formula-safe CSV text and streamed downloads."""

from __future__ import annotations

import dataclasses
import unicodedata
from collections.abc import AsyncIterable, AsyncIterator
from typing import TYPE_CHECKING

from hinoki.admin.actions import validate_filename, validate_media_type
from hinoki.db import Database
from hinoki.http.response import Response
from hinoki.http.stream import Stream
from hinoki.orm.context import database_var, use_database

if TYPE_CHECKING:
    from hinoki.admin.site import Site

_FORMULA_PREFIXES = (
    "=",
    "+",
    "-",
    "@",
    "\t",
    "\r",
    "\n",
    "\uff1d",
    "\uff0b",
    "\uff0d",
    "\uff20",
)


def _is_leading_ignorable(char: str) -> bool:
    return char.isspace() or unicodedata.category(char).startswith("C")


def spreadsheet_text(value: object) -> str:
    """Return ``value`` as text escaped against spreadsheet formula injection.

    Values starting with ``=``, ``+``, ``-``, ``@``, tab, newline, carriage
    return, or their full-width Unicode forms—including after leading
    whitespace or control characters—are prefixed with a leading single quote."""
    text = "" if value is None else str(value)
    if text.startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    start = next(
        (i for i, ch in enumerate(text) if not _is_leading_ignorable(ch)),
        len(text),
    )
    if text[start:].startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text


@dataclasses.dataclass(frozen=True, slots=True)
class StreamDownload:
    """A streamed safe file download returned by an admin page handler."""

    chunks: AsyncIterable[bytes | str]
    filename: str
    media_type: str = "text/csv; charset=utf-8"

    def __post_init__(self) -> None:
        if not hasattr(self.chunks, "__aiter__"):
            raise TypeError("StreamDownload chunks must be an async iterable")
        validate_filename(self.filename)
        validate_media_type(self.media_type)


async def _with_database(
    chunks: AsyncIterable[bytes | str], database: Database
) -> AsyncIterator[bytes | str]:
    """Re-enter ``database`` around each step of a streamed download."""
    iterator = aiter(chunks)
    while True:
        try:
            with use_database(database):
                chunk = await anext(iterator)
        except StopAsyncIteration:
            break
        yield chunk


def stream_download_response(site: Site, result: StreamDownload) -> Response:
    """Build a streamed attachment response with the admin's security headers."""
    from hinoki.admin.site import SECURITY_HEADERS  # noqa: PLC0415 - avoid cycle at import

    headers = [
        *SECURITY_HEADERS,
        ("content-disposition", f'attachment; filename="{result.filename}"'),
    ]
    if site.fresh:
        from hinoki.admin.csrf import cookie_header  # noqa: PLC0415 - local helper

        headers.append(
            cookie_header(
                site.request,
                site.token,
                site.admin.base,
                secure=site.admin.secure_cookies,
                name=site.admin.csrf.cookie,
            )
        )
    database = database_var.get()
    chunks = (
        _with_database(result.chunks, database)
        if database is not None
        else result.chunks
    )
    return Stream(chunks, headers=headers, content_type=result.media_type)
