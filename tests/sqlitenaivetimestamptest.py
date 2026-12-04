"""Offset-less SQLite timestamp text reads as UTC on both read lanes."""

import logging
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hinoki import API, Hinoki, Schema, core, crud
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, QuerySet, field, use_database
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
# column filled by the database, so the stored value has no offset.
TABLE = (
    "CREATE TABLE naive_ts_rows (id integer PRIMARY KEY, name text NOT NULL, "
    "created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP)"
)
LEGACY_TABLE = TABLE.replace("created_at timestamp", "created_at datetime")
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


@pytest.fixture(params=[TABLE, LEGACY_TABLE], ids=["timestamp", "datetime"])
async def worker(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[KisoWorker]:
    path = tmp_path / "naive.db"
    seed(path, request.param)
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


async def test_a_model_read_and_a_write_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "model.db"
    seed(path, LEGACY_TABLE)
    database = await Database.connect(f"sqlite://{path}", max_size=1)
    with use_database(database):
        loaded = await LegacyRow.filter(id=2).aget()
        assert loaded.created_at == datetime(2025, 3, 1, 10, 0, 0, 250000, tzinfo=UTC)
        written = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
        await LegacyRow(id=9, name="new", created_at=written).insert()
        assert (await LegacyRow.filter(id=9).aget()).created_at == written
    database.close()
    stored = sqlite3.connect(path).execute(
        "SELECT created_at FROM naive_ts_rows WHERE id = 9"
    )
    assert stored.fetchone()[0] == "2026-01-02T03:04:05.000000Z"


@pytest.mark.parametrize("native", [True, False], ids=["native", "python"])
async def test_garbage_text_is_a_500_that_names_the_column_not_the_value(
    worker: KisoWorker,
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
    assert "created_at" in caplog.text
