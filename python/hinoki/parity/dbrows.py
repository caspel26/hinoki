"""Read-only database rows for ``hinoki parity``.

The SQL in a catalogue is the one text the runner sends to a database, so it
is checked by a lexer that accepts one ``select``/``with`` statement and rejects
comments, statement separators, backslashes, unsupported placeholders, write
keywords and known side-effect functions. The database also enforces a
read-only transaction and a statement time limit.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import re
import sqlite3
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hinoki.db import Database

MAX_ROWS = 1000
TIMEOUT_SECONDS = 5.0
SQLITE_PREFIX = "sqlite://"
FORBIDDEN = frozenset(
    {
        "into",
        "copy",
        "insert",
        "update",
        "delete",
        "merge",
        "truncate",
        "drop",
        "alter",
        "create",
        "grant",
        "revoke",
        "call",
        "execute",
        "pragma",
        "attach",
        "detach",
    }
)
FORBIDDEN_FUNCTIONS = frozenset(
    {
        "set_config",
        "pg_sleep",
        "pg_sleep_for",
        "pg_sleep_until",
        "pg_cancel_backend",
        "pg_terminate_backend",
        "pg_notify",
        "loread",
        "lowrite",
        "sleep",
        "benchmark",
        "get_lock",
        "release_lock",
        "release_all_locks",
        "ts_stat",
        "ts_rewrite",
    }
)
FORBIDDEN_FUNCTION_PREFIXES = (
    "pg_advisory_",
    "pg_try_advisory_",
    "lo_",
    "query_to_xml",
)
_TOKEN = re.compile(
    r"""(?P<space>\s+)
    |(?P<string>'(?:[^']|'')*')
    |(?P<quoted>"(?:[^"]|"")*"|`[^`]*`)
    |(?P<dollar>\$(?:[^\W\d]\w*)?\$)
    |(?P<escaped>[Uu]&")
    |(?P<param>\$[0-9]+)
    |(?P<word>[^\W\d]\w*)
    |(?P<number>[0-9][0-9._a-zA-Z]*)
    |(?P<punct>[-+*/%<>=!|&^~(),.:\[\]@])
    """,
    re.VERBOSE,
)
_PARAM = re.compile(r"\$([0-9]+)")


class SqlRefused(ValueError):
    """The catalogue SQL is not a plain read; it is never sent."""


class DbError(Exception):
    """A database side failed; the message never names the DSN."""


class RowCapError(DbError):
    """The query returned more than ``MAX_ROWS`` rows."""


@dataclass(frozen=True, slots=True)
class CheckedSql:
    sql: str
    placeholders: int


def _refuse_characters(sql: str) -> None:
    if not sql.strip():
        raise SqlRefused("the SQL is empty")
    if "\\" in sql:
        raise SqlRefused("backslashes are not allowed in the SQL")
    for char in sql:
        if char not in "\t\n\r " and unicodedata.category(char) in {"Cc", "Cf"}:
            raise SqlRefused("control or invisible characters are not allowed")


def _skip_dollar_quote(sql: str, position: int, tag: str) -> int:
    end = sql.find(tag, position)
    if end < 0:
        raise SqlRefused("an unterminated dollar-quoted string")
    return end + len(tag)


def _tokens(sql: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    position = 0
    while position < len(sql):
        match = _TOKEN.match(sql, position)
        if match is None:
            raise SqlRefused(_why_refused(sql[position:]))
        kind = match.lastgroup or ""
        if kind == "punct" and sql.startswith(("--", "/*"), match.start()):
            raise SqlRefused("comments are not allowed in the SQL")
        if kind == "escaped":
            raise SqlRefused("Unicode-escaped identifiers are not allowed in the SQL")
        position = match.end()
        text = match.group()
        if kind == "dollar":
            position = _skip_dollar_quote(sql, position, text)
            text = sql[match.start() : position]
            kind = "string"
        found.append((kind, text))
    return found


def _why_refused(rest: str) -> str:
    if rest.startswith(("--", "/*", "#")):
        return "comments are not allowed in the SQL"
    if rest.startswith(";"):
        return "only a single statement is allowed (no ';')"
    if rest.startswith("?"):
        return "use $1, $2, ... placeholders, not '?'"
    return "an unterminated string or an unsupported character"


def guard(sql: str, params: int = 0) -> CheckedSql:
    """The statement if it is one plain ``select``/``with``, else ``SqlRefused``."""
    _refuse_characters(sql)
    tokens = [(k, t) for k, t in _tokens(sql) if k != "space"]
    if (
        not tokens
        or tokens[0][0] != "word"
        or tokens[0][1].lower() not in {"select", "with"}
    ):
        raise SqlRefused("only select or with statements are allowed")
    _check_names(tokens)
    used = {int(n) for k, t in tokens if k == "param" for n in _PARAM.findall(t)}
    if used != set(range(1, params + 1)):
        raise SqlRefused(
            f"the SQL uses placeholders {sorted(used)} but has {params} params"
        )
    return CheckedSql(sql, len(used))


def _check_names(tokens: list[tuple[str, str]]) -> None:
    for index, (kind, text) in enumerate(tokens):
        if kind == "word" and text.lower() in FORBIDDEN:
            raise SqlRefused(f"the word {text.upper()} is not allowed in the SQL")
        if kind not in {"word", "quoted"} or index + 1 == len(tokens):
            continue
        if tokens[index + 1] != ("punct", "("):
            continue
        name = (text[1:-1] if kind == "quoted" else text).lower()
        if name in FORBIDDEN_FUNCTIONS or name.startswith(FORBIDDEN_FUNCTION_PREFIXES):
            raise SqlRefused(f"the function {name} is not allowed in the SQL")


def to_sqlite(checked: CheckedSql) -> str:
    """``$n`` placeholders as SQLite's numbered ``?n``, outside quotes only."""
    out: list[str] = []
    for kind, text in _tokens(checked.sql):
        out.append(f"?{text[1:]}" if kind == "param" else text)
    return "".join(out)


FAMILIES = {
    "sqlite": "sqlite",
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "mariadb": "mysql",
}


def family(dsn: str) -> str:
    """``sqlite``, ``postgres`` or ``mysql`` (also MariaDB); else refused."""
    found = FAMILIES.get(dsn.partition("://")[0].lower())
    if found is None:
        raise DbError("the database URL scheme is not sqlite, postgres or mysql")
    return found


def canonical_value(value: Any) -> Any:
    """JSON-ready form: Decimal as text, dates as ISO 8601, bytes as base64."""
    if isinstance(value, bool | int | float | str) or value is None:
        return value
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)  # Decimal, UUID and anything else with a text form


def canonical_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: canonical_value(v) for k, v in row.items()} for row in rows]


def _sqlite_rows(dsn: str, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    location = dsn.removeprefix(SQLITE_PREFIX).partition("?")[0]
    if location in {"", ":memory:"}:
        raise DbError("an in-memory SQLite database cannot be compared")
    path = Path(location)
    if not path.is_file():
        raise DbError("the SQLite database file does not exist")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        limit = time.monotonic() + TIMEOUT_SECONDS
        connection.set_progress_handler(lambda: int(time.monotonic() > limit), 1000)
        cursor = connection.execute(sql, params)
        names = [column[0] for column in cursor.description or ()]
        fetched = cursor.fetchmany(MAX_ROWS + 1)
    except sqlite3.Error as error:
        raise DbError(f"sqlite: {error}") from error
    finally:
        connection.close()
    return [dict(zip(names, row, strict=True)) for row in fetched]


class _Rollback(Exception):
    """Ends the read-only transaction without committing."""


async def _server_rows(
    dsn: str, sql: str, params: Sequence[Any]
) -> list[dict[str, Any]]:
    database = await Database.connect(dsn, max_size=1, wait=TIMEOUT_SECONDS)
    try:
        mysql = database.dialect in {"mysql", "mariadb"}
        if mysql:
            await database.aexecute("SET SESSION TRANSACTION READ ONLY")
            await database.aexecute(_mysql_limit(database.dialect))
        rows: list[dict[str, Any]] = []
        try:
            async with database.atomic():
                if not mysql:
                    await database.aexecute("SET TRANSACTION READ ONLY")
                    milliseconds = int(TIMEOUT_SECONDS * 1000)
                    await database.aexecute(
                        f"SET LOCAL statement_timeout = '{milliseconds}ms'"
                    )
                bounded = (
                    f"SELECT * FROM ({sql}) AS _hinoki_parity_q LIMIT {MAX_ROWS + 1}"  # noqa: S608 - checked SQL
                )
                rows = [dict(row) for row in await database.afetch(bounded, *params)]
                raise _Rollback
        except _Rollback:
            pass
        return rows
    finally:
        database.close()


def _mysql_limit(dialect: str) -> str:
    if dialect == "mariadb":
        return f"SET SESSION max_statement_time = {int(TIMEOUT_SECONDS)}"
    return f"SET SESSION max_execution_time = {int(TIMEOUT_SECONDS * 1000)}"


async def afetch_rows(
    dsn: str, checked: CheckedSql, params: Sequence[Any]
) -> list[dict[str, Any]]:
    """The query's rows from a read-only transaction; ``DbError`` otherwise.

    More than ``MAX_ROWS`` rows raises ``RowCapError``. Messages never contain
    the DSN or its password."""
    kind = family(dsn)
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS + 2):
            if kind == "sqlite":
                rows = await asyncio.to_thread(
                    _sqlite_rows, dsn, to_sqlite(checked), params
                )
            else:
                rows = await _server_rows(dsn, checked.sql, params)
    except DbError:
        raise
    except TimeoutError as error:
        raise DbError("the query exceeded its time limit") from error
    except Exception as error:
        raise DbError(f"{type(error).__name__}: {error}") from error
    if len(rows) > MAX_ROWS:
        raise RowCapError(f"more than {MAX_ROWS} rows")
    return canonical_rows(rows)
