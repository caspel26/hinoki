"""Offset-less SQLite timestamp text reads as UTC on both read lanes, whether the
column is declared as a timestamp or, as in a legacy table, as plain ``text``."""

import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import pytest

from hinoki import API, Hinoki, Schema, core, crud
from hinoki.db import Database, DatabaseModule
from hinoki.errors import FieldError
from hinoki.orm import Model, OnDelete, QuerySet, field, foreign_key, use_database
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings, ServerSettings
from tests.crudnativereadtest import assert_armed, request


class LegacyRow(Model, table="naive_ts_rows"):
    id: int = field(primary_key=True)
    name: str
    created_at: datetime


class LegacyRowOut(Schema):
    id: int
    name: str
    created_at: datetime


@crud(LegacyRow, path="/legacy", read=LegacyRowOut)
class Legacy(API):
    pass


# `created_at` is declared as a legacy table would: a TIMESTAMP or DATETIME
# column, or plain TEXT, filled by the database, so the stored value has no offset.
TABLE = (
    "CREATE TABLE naive_ts_rows (id integer PRIMARY KEY, name text NOT NULL, "
    "created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP)"
)
LEGACY_TABLE = TABLE.replace("created_at timestamp", "created_at datetime")
TEXT_TABLE = TABLE.replace("created_at timestamp", "created_at text")
PRIVATE_TEXT = "do-not-echo-this-value"


def seed(path: Path, table: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute(table)
    connection.executemany(
        "INSERT INTO naive_ts_rows (id, name, created_at) VALUES (?, ?, ?)",
        [
            (1, "space", "2025-03-01 10:00:00"),
            (2, "fraction", "2025-03-01 10:00:00.250"),
            (3, "t-shape", "2025-03-01T10:00:00"),
            (4, "offset", "2025-03-01T12:00:00+02:00"),
        ],
    )
    connection.execute("INSERT INTO naive_ts_rows (id, name) VALUES (5, 'default')")
    connection.commit()
    connection.close()


@pytest.fixture(
    params=[TABLE, LEGACY_TABLE, TEXT_TABLE], ids=["timestamp", "datetime", "text"]
)
def table(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
async def worker(table: str, tmp_path: Path) -> AsyncIterator[KisoWorker]:
    path = tmp_path / "naive.db"
    seed(path, table)
    app = Hinoki(
        settings=AppSettings(
            server=ServerSettings(trusted_proxies=("127.0.0.1",), trust_request_id=True)
        ),
        include=[Legacy],
        modules=[DatabaseModule(f"sqlite:///{path}")],
    )
    started = KisoWorker(app, "127.0.0.1", 0)
    await started.start()
    try:
        yield started
    finally:
        await started.stop()


def forbid_python_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> QuerySet[Model]:
        raise AssertionError("the Python lane served a native-only request")

    monkeypatch.setattr(Legacy, "get_queryset", refuse)


async def read_all(started: KisoWorker) -> dict[int, str]:
    port = started.address[1]
    status, _headers, body = await request(port, "GET", "/legacy?page_size=50")
    assert status == 200, body
    return {item["id"]: item["created_at"] for item in core.decode_json(body)["items"]}


EXPECTED = {
    1: "2025-03-01T10:00:00+00:00",
    2: "2025-03-01T10:00:00.250000+00:00",
    3: "2025-03-01T10:00:00+00:00",
    4: "2025-03-01T10:00:00+00:00",
}


def assert_utc(read: dict[int, str]) -> None:
    for key, expected in EXPECTED.items():
        assert datetime.fromisoformat(read[key]) == datetime.fromisoformat(expected)
        assert datetime.fromisoformat(read[key]).utcoffset() == UTC.utcoffset(None)
    assert datetime.fromisoformat(read[5]).tzinfo is not None  # CURRENT_TIMESTAMP


async def test_native_read_takes_offsetless_text_as_utc(
    worker: KisoWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "_check_crud_snapshots", lambda: None)
    assert_armed(worker)
    forbid_python_reads(monkeypatch)
    assert_utc(await read_all(worker))


async def test_python_lane_takes_offsetless_text_as_utc(worker: KisoWorker) -> None:
    worker.core._disarm_crud_plans()
    assert_utc(await read_all(worker))


@pytest.mark.parametrize("table", [LEGACY_TABLE, TEXT_TABLE], ids=["datetime", "text"])
async def test_a_model_read_and_a_write_round_trip(tmp_path: Path, table: str) -> None:
    path = tmp_path / "model.db"
    seed(path, table)
    database = await Database.connect(f"sqlite://{path}", max_size=1)
    with use_database(database):
        loaded = await LegacyRow.filter(id=2).aget()
        assert loaded.created_at == datetime(2025, 3, 1, 10, 0, 0, 250000, tzinfo=UTC)
        offset = await LegacyRow.filter(id=4).aget()
        assert offset.created_at == datetime(2025, 3, 1, 10, 0, tzinfo=UTC)
        assert (await LegacyRow.filter(id=5).aget()).created_at.tzinfo is UTC
        written = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        await LegacyRow(id=9, name="new", created_at=written).insert()
        assert (await LegacyRow.filter(id=9).aget()).created_at == written
    database.close()
    stored = sqlite3.connect(path).execute(
        "SELECT created_at FROM naive_ts_rows WHERE id = 9"
    )
    assert stored.fetchone()[0] == "2026-01-02T03:04:05.000000Z"


class TextRow(Model, table="naive_ts_rows"):
    """The same table mapped as text: a ``str`` field is never converted."""

    id: int = field(primary_key=True)
    name: str
    created_at: str


async def test_a_str_model_over_a_text_column_keeps_the_text(tmp_path: Path) -> None:
    path = tmp_path / "str.db"
    seed(path, TEXT_TABLE)
    database = await Database.connect(f"sqlite://{path}", max_size=1)
    with use_database(database):
        assert (await TextRow.filter(id=1).aget()).created_at == "2025-03-01 10:00:00"
    database.close()


class MixedOut(Schema):
    id: int
    name: str
    created_at: datetime


@crud(TextRow, path="/mixed", read=MixedOut)
class Mixed(API):
    pass


async def test_a_str_model_read_as_a_datetime_is_a_500_naming_the_field(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The conversion follows the model's field type: a ``str`` model is not
    changed, so a ``datetime`` read schema over it is a server fault."""
    path = tmp_path / "mixed.db"
    seed(path, TEXT_TABLE)
    app = Hinoki(
        settings=AppSettings(
            server=ServerSettings(trusted_proxies=("127.0.0.1",), trust_request_id=True)
        ),
        include=[Mixed],
        modules=[DatabaseModule(f"sqlite:///{path}")],
    )
    started = KisoWorker(app, "127.0.0.1", 0)
    await started.start()
    try:
        with caplog.at_level(logging.DEBUG):
            status, _headers, body = await request(
                started.address[1], "GET", "/mixed/1"
            )
    finally:
        await started.stop()
    assert status == 500
    assert b"2025-03-01" not in body
    assert (
        "a stored TextRow row does not satisfy MixedOut: created_at (datetime)"
        in caplog.text
    )
    assert "2025-03-01 10:00:00" not in caplog.text


class ReaderRow(Model, table="naive_ts_rows"):
    """A ``date`` field has a reader, so rows are built by ``Model.from_row``."""

    id: int = field(primary_key=True)
    name: str
    created_at: datetime
    seen: date | None = None


async def test_the_from_row_path_reads_text_like_the_row_plan(tmp_path: Path) -> None:
    assert ReaderRow.row_plan() is None
    assert LegacyRow.row_plan() is not None
    path = tmp_path / "reader.db"
    seed(path, TEXT_TABLE)
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE naive_ts_rows ADD COLUMN seen text")
    connection.execute(
        "UPDATE naive_ts_rows SET created_at = 'private-garbage' WHERE id = 3"
    )
    connection.commit()
    connection.close()
    database = await Database.connect(f"sqlite://{path}", max_size=1)
    with use_database(database):
        loaded = await ReaderRow.filter(id__in=[1, 2, 4]).order_by("id").fetch()
        assert [item.created_at.tzinfo for item in loaded] == [UTC] * 3
        assert loaded[1].created_at.microsecond == 250000
        assert loaded[2].created_at == datetime(2025, 3, 1, 10, 0, tzinfo=UTC)
        with pytest.raises(FieldError) as raised:
            await ReaderRow.filter(id=3).aget()
    database.close()
    assert str(raised.value) == (
        "ReaderRow.created_at: database value is not a valid datetime"
    )


class Author(Model, table="naive_ts_authors"):
    id: int = field(primary_key=True)
    joined_at: datetime


class Post(Model, table="naive_ts_posts"):
    id: int = field(primary_key=True)
    author_id: int | None = foreign_key(
        Author, on_delete=OnDelete.CASCADE, related_name="posts"
    )


@pytest.mark.parametrize("decl", ["timestamp", "text"])
async def test_related_models_read_text_as_utc(tmp_path: Path, decl: str) -> None:
    path = tmp_path / "related.db"
    connection = sqlite3.connect(path)
    connection.execute(
        f"CREATE TABLE naive_ts_authors (id integer PRIMARY KEY, joined_at {decl})"
    )
    connection.execute(
        "CREATE TABLE naive_ts_posts (id integer PRIMARY KEY, "
        "author_id integer REFERENCES naive_ts_authors (id))"
    )
    connection.execute("INSERT INTO naive_ts_authors VALUES (1, '2025-03-01 10:00:00')")
    connection.execute("INSERT INTO naive_ts_authors VALUES (2, ?)", (PRIVATE_TEXT,))
    connection.execute("INSERT INTO naive_ts_posts VALUES (1, 1), (2, 2)")
    connection.commit()
    connection.close()
    expected = datetime(2025, 3, 1, 10, 0, tzinfo=UTC)
    database = await Database.connect(f"sqlite://{path}", max_size=1)
    with use_database(database):
        joined = await Post.filter(id=1).select_related("author").fetch()
        assert cast(Any, joined[0]).author.joined_at == expected
        prefetched = await Post.filter(id=1).prefetch_related("author").fetch()
        assert cast(Any, prefetched[0]).author.joined_at == expected
        for query in (
            Post.filter(id=2).select_related("author"),
            Post.filter(id=2).prefetch_related("author"),
        ):
            # A declared timestamp column fails in the decoder, which names the
            # column (a `select_related` join: the alias the query gave it).
            with pytest.raises(Exception, match=r"joined_at|rel_author__1") as raised:
                await query.fetch()
            assert PRIVATE_TEXT not in str(raised.value)
    database.close()


@pytest.mark.parametrize("native", [True, False], ids=["native", "python"])
async def test_garbage_text_is_a_500_that_names_the_column_not_the_value(
    worker: KisoWorker,
    table: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    native: bool,
) -> None:
    connection = sqlite3.connect(tmp_path / "naive.db")
    connection.execute(
        "UPDATE naive_ts_rows SET created_at = ? WHERE id = 1", (PRIVATE_TEXT,)
    )
    connection.commit()
    connection.close()
    if native:
        monkeypatch.setattr(worker, "_check_crud_snapshots", lambda: None)
        forbid_python_reads(monkeypatch)
    else:
        worker.core._disarm_crud_plans()
    with caplog.at_level(logging.DEBUG):
        status, _headers, body = await request(worker.address[1], "GET", "/legacy/1")
    assert status == 500
    assert PRIVATE_TEXT.encode() not in body
    assert PRIVATE_TEXT not in caplog.text
    # A declared timestamp column fails in the decoder, naming the column; a text
    # column mapped by a datetime field fails where the model reads it, and the
    # native lane's fallback adds its own prefix.
    if table == TEXT_TABLE:
        found = "LegacyRow.created_at: database value is not a valid datetime"
        assert found in caplog.text
        assert ("a stored row could not be hydrated: " + found in caplog.text) is native
    else:
        assert 'column "created_at"' in caplog.text


async def test_a_hydration_fault_in_the_native_fallback_names_fields_not_values(
    worker: KisoWorker,
) -> None:
    pipeline = worker.pipeline
    action = next(
        index
        for index, selection in enumerate(pipeline.crud_plan_selections)
        if selection is not None and selection.action == "retrieve"
    )
    good = {"id": 1, "name": "a", "created_at": "2025-03-01 10:00:00"}
    for row, expected in (
        (
            {**good, "name": None},
            "a stored LegacyRow row does not satisfy LegacyRowOut: name (",
        ),
        (
            {**good, "created_at": PRIVATE_TEXT},
            "a stored row could not be hydrated: LegacyRow.created_at: "
            "database value is not a valid datetime",
        ),
    ):
        with pytest.raises(RuntimeError) as raised:
            await pipeline._hydrate_native_rows(action, ([row], None))
        assert expected in str(raised.value)
        assert PRIVATE_TEXT not in str(raised.value)
