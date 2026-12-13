# ruff: noqa: S608, S105 - synthetic identifiers and a fake DSN, built by the test
"""The SQL guard and read-only row fetch of ``hinoki parity``.

SQLite always runs; PostgreSQL runs when HINOKI_TEST_DATABASE_URL points at a
disposable server. Which statements are refused by parsing and which by the
read-only transaction or the time limit is pinned here.
"""

from __future__ import annotations

import datetime
import decimal
import os
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki.db import Database
from hinoki.parity import dbrows
from hinoki.parity.dbrows import (
    CheckedSql,
    DbError,
    RowCapError,
    SqlRefused,
    afetch_rows,
    canonical_value,
    family,
    guard,
)

POSTGRES = os.environ.get("HINOKI_TEST_DATABASE_URL")
needs_postgres = pytest.mark.skipif(POSTGRES is None, reason="no PostgreSQL URL")

REFUSED_BY_PARSING = [
    ("select 1; select 2", "single statement"),
    ("select 1;", "single statement"),
    ("select 1 -- x", "comments"),
    ("select 1 /* x */", "comments"),
    ("select 1 # x", "comments"),
    ("copy t to stdout", "select or with"),
    ("select * into t2 from t", "INTO"),
    ("with d as (delete from t returning *) select * from d", "DELETE"),
    ("with d as (insert into t values (1) returning *) select * from d", "INSERT"),
    ("delete from t", "select or with"),
    ("select 1; delete from t", "single statement"),
    ("", "empty"),
    ("select '\\'; delete from t; --'", "backslashes"),
    ("select 1 where a = ?", "placeholders"),
    ("select 1\x00", "control"),
    ("select 'x", "unterminated"),
    ("select $$ x", "unterminated"),
    ("update t set a = 1", "select or with"),
    ("select a from t for update", "UPDATE"),
]


@pytest.mark.parametrize(("sql", "why"), REFUSED_BY_PARSING)
def test_guard_refuses(sql: str, why: str) -> None:
    with pytest.raises(SqlRefused, match=why):
        guard(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "select 1",
        "SELECT 'a;b' AS x",
        "select 'it''s; fine -- not a comment'",
        'select "a;b" from t',
        "select $q$ ; -- $q$",
        "select $$ delete ; $$",
        "with x as (select 1 as a) select a from x",
        "select a from t order by a limit 5",
        "select a - -1, b / 2 from t",
    ],
)
def test_guard_accepts_plain_reads(sql: str) -> None:
    assert guard(sql).sql == sql


def test_placeholders_must_match_the_params() -> None:
    assert guard("select $1, $2", 2).placeholders == 2
    with pytest.raises(SqlRefused, match="placeholders"):
        guard("select $1", 2)
    with pytest.raises(SqlRefused, match="placeholders"):
        guard("select 1", 1)
    assert dbrows.to_sqlite(guard("select $2, '$1', $1", 2)) == "select ?2, '$1', ?1"


def test_canonical_values() -> None:
    assert canonical_value(decimal.Decimal("1.50")) == "1.50"
    assert (
        canonical_value(datetime.datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05"
    )
    assert canonical_value(b"\x00\xff") == "AP8="
    assert canonical_value(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert canonical_value(True) is True


def test_family_by_scheme() -> None:
    assert family("sqlite:///x.db") == "sqlite"
    assert family("postgres://u@h/d") == "postgres"
    assert family("postgresql://u@h/d") == "postgres"
    assert family("mariadb://u@h/d") == "mysql"
    with pytest.raises(DbError):
        family("oracle://u@h/d")


@pytest.fixture
def sqlite_url(tmp_path: Path) -> str:
    path = tmp_path / "rows.db"
    with sqlite3.connect(path) as connection:
        connection.execute("create table t (id integer primary key, name text)")
        connection.executemany("insert into t values (?, ?)", [(1, "a"), (2, "b")])
    return f"sqlite://{path}"


async def test_sqlite_rows_are_fetched_in_order(sqlite_url: str) -> None:
    rows = await afetch_rows(
        sqlite_url, guard("select id, name from t where id >= $1 order by id", 1), [1]
    )
    assert rows == [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]


async def test_sqlite_is_read_only_even_when_the_guard_is_bypassed(
    sqlite_url: str,
) -> None:
    for sql in ("delete from t", "insert into t values (3, 'c')", "drop table t"):
        with pytest.raises(DbError):
            await afetch_rows(sqlite_url, CheckedSql(sql, 0), [])
    assert len(await afetch_rows(sqlite_url, guard("select id from t"), [])) == 2


async def test_sqlite_missing_file_and_memory_are_errors(tmp_path: Path) -> None:
    with pytest.raises(DbError, match="does not exist"):
        await afetch_rows(f"sqlite://{tmp_path}/none.db", guard("select 1"), [])
    assert not (tmp_path / "none.db").exists()
    with pytest.raises(DbError, match="in-memory"):
        await afetch_rows("sqlite://:memory:", guard("select 1"), [])


async def test_row_cap(sqlite_url: str) -> None:
    sql = (
        "with recursive c(x) as "
        "(select 1 union all select x + 1 from c where x < 1500) select x from c"
    )
    with pytest.raises(RowCapError):
        await afetch_rows(sqlite_url, guard(sql), [])
    ok = sql.replace("1500", "1000")
    assert len(await afetch_rows(sqlite_url, guard(ok), [])) == 1000


async def test_sqlite_time_limit(
    sqlite_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dbrows, "TIMEOUT_SECONDS", 0.5)
    forever = (
        "with recursive c(x) as (select 1 union all select x + 1 from c) "
        "select count(*) from c"
    )
    started = time.monotonic()
    with pytest.raises(DbError):
        await afetch_rows(sqlite_url, guard(forever), [])
    assert time.monotonic() - started < 5


async def test_errors_never_carry_the_dsn(tmp_path: Path) -> None:
    secret_dsn = "postgres://user:pa55w0rd-secret@127.0.0.1:1/none"
    with pytest.raises(DbError) as caught:
        await afetch_rows(secret_dsn, guard("select 1"), [])
    assert "pa55w0rd-secret" not in str(caught.value)
    assert "pa55w0rd-secret" not in repr(caught.value)


@pytest.fixture
async def pg_objects() -> AsyncIterator[tuple[str, str]]:
    """A table with one row and a sequence, dropped afterwards."""
    assert POSTGRES is not None
    suffix = uuid.uuid4().hex[:8]
    table, sequence = f"parity_t_{suffix}", f"parity_s_{suffix}"
    database = await Database.connect(POSTGRES)
    await database.aexecute(f"create table {table} (a int)")
    await database.aexecute(f"insert into {table} values (1)")
    await database.aexecute(f"create sequence {sequence}")
    try:
        yield table, sequence
    finally:
        await database.aexecute(f"drop table {table}")
        await database.aexecute(f"drop sequence {sequence}")
        database.close()


@needs_postgres
async def test_postgres_rows() -> None:
    assert POSTGRES is not None
    rows = await afetch_rows(POSTGRES, guard("select 1 as one, 'x'::text as t"), [])
    assert rows == [{"one": 1, "t": "x"}]


@needs_postgres
async def test_postgres_read_only_layer_stops_what_the_guard_cannot_judge(
    pg_objects: tuple[str, str],
) -> None:
    assert POSTGRES is not None
    table, sequence = pg_objects
    bypassed = [
        f"delete from {table}",
        f"with d as (delete from {table} returning a) select * from d",
        f"create table {table}_x (a int)",
        f"select nextval('{sequence}')",
        f"select setval('{sequence}', 100)",
    ]
    for sql in bypassed:
        with pytest.raises(DbError):
            await afetch_rows(POSTGRES, CheckedSql(sql, 0), [])
    still = await afetch_rows(POSTGRES, guard(f"select a from {table}"), [])
    assert still == [{"a": 1}]
    state = await afetch_rows(POSTGRES, guard(f"select is_called from {sequence}"), [])
    assert state == [{"is_called": False}]
    # the guard lets the sequence calls through: only the server stops them
    guard(f"select nextval('{sequence}')")
    with pytest.raises(SqlRefused):
        guard(f"with d as (delete from {table} returning a) select * from d")


@needs_postgres
async def test_postgres_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    assert POSTGRES is not None
    monkeypatch.setattr(dbrows, "TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(DbError):
        await afetch_rows(POSTGRES, CheckedSql("select pg_sleep(10)", 0), [])
    assert time.monotonic() - started < 5


@pytest.mark.parametrize(
    "function",
    [
        "set_config",
        "pg_sleep",
        "pg_advisory_lock",
        "pg_advisory_lock_shared",
        "pg_try_advisory_lock",
        "pg_try_advisory_lock_shared",
        "pg_advisory_xact_lock",
        "lo_export",
        "lo_import",
        "loread",
        "lowrite",
    ],
)
def test_guard_refuses_known_side_effect_functions_even_when_quoted(
    function: str,
) -> None:
    for name in (function.upper(), f'pg_catalog."{function}"'):
        with pytest.raises(SqlRefused, match=rf"function {function}"):
            guard(f"select {name}(1)")
    assert guard(f"select '{function}(1)'").placeholders == 0


@pytest.mark.parametrize(
    "sql",
    [
        """select U&"set!005Fconfig" UESCAPE '!' ('statement_timeout', '0', true)""",
        """select u&"pg!005Fsleep" uescape '!' (1)""",
    ],
)
def test_guard_refuses_unicode_escaped_identifiers(sql: str) -> None:
    with pytest.raises(SqlRefused, match="Unicode-escaped"):
        guard(sql)


@pytest.mark.parametrize(
    "function",
    ["query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema", "ts_stat"],
)
def test_guard_refuses_functions_that_run_sql_given_as_text(function: str) -> None:
    with pytest.raises(SqlRefused, match=rf"function {function}"):
        guard(f"select {function}('select 1')")


@needs_postgres
async def test_postgres_caps_rows_before_evaluating_an_extra_row() -> None:
    assert POSTGRES is not None
    limit = dbrows.MAX_ROWS
    query = (
        "select case when i > $1 then 1 / (i-i) else i end as n "
        "from generate_series(1, $2) as s(i)"
    )
    checked = guard(query, 2)
    rows = await afetch_rows(POSTGRES, checked, [limit, limit])
    assert len(rows) == limit
    assert rows[-1] == {"n": limit}
    with pytest.raises(RowCapError, match=f"more than {limit} rows"):
        await afetch_rows(POSTGRES, checked, [limit + 1, limit + 2])
