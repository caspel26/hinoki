"""The NSS precedence of the generated update on a Kiso and a Granian worker."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hinoki.db import Database
from hinoki.orm import use_database
from hinoki.orm.migrations import create_table_sql, table_state
from tests.crudinputerrorstest import (
    ALICE,
    ALICE_ROW,
    BOB,
    NOBODY,
    SEMANTIC_MAX,
    STRUCTURAL_MAX,
    Account,
    Archive,
)
from tests.runtime.adminworkerstest import call, stop
from tests.runtime.harness import free_port

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.runtime
CASES = [
    (NOBODY, {"username": 5}, 422),
    (BOB, {"username": "x" * (STRUCTURAL_MAX + 1)}, 422),
    (NOBODY, {"username": ""}, 403),
    (BOB, {"username": ""}, 404),
    (ALICE, {"username": ""}, 400),
    (BOB, {"username": "x" * (SEMANTIC_MAX + 1)}, 404),
    (ALICE, {"username": "x" * (SEMANTIC_MAX + 1)}, 400),
    (ALICE, {"username": "ok"}, 200),
]


async def seed(url: str) -> None:
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Account, Archive):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Archive.acreate(
                id=ALICE_ROW,
                user_id="acc-alice",
                username="a",
                password="x",  # noqa: S106
            )
    finally:
        database.close()


def wait_listening(port: int) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with (
            contextlib.suppress(OSError),
            socket.create_connection(("127.0.0.1", port), 0.5),
        ):
            return
        time.sleep(0.1)
    raise AssertionError("server did not listen")


@pytest.fixture(params=["kiso", "granian"])
def port(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[int]:
    url = f"sqlite://{tmp_path / 'lanes.sqlite3'}"
    asyncio.run(seed(url))
    chosen = free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "hinoki",
            "serve",
            "tests.crudserve:app",
            "--server",
            request.param,
            "--port",
            str(chosen),
        ],
        cwd=ROOT,
        env={**os.environ, "CRUD_DB_URL": url},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        wait_listening(chosen)
        yield chosen
    finally:
        stop(process)


@pytest.mark.parametrize(("who", "body", "status"), CASES)
def test_the_precedence_holds_on_a_server_worker(
    port: int, who: dict[str, str], body: dict[str, Any], status: int
) -> None:
    got, _, _ = call(
        port,
        "PATCH",
        f"/hook/{ALICE_ROW}",
        json.dumps(body).encode(),
        {**who, "content-type": "application/json"},
    )
    assert got == status


def test_a_missing_row_is_a_404(port: int) -> None:
    got, _, _ = call(
        port,
        "PATCH",
        f"/hook/{UUID(int=99)}",
        b'{"username": ""}',
        {**BOB, "content-type": "application/json"},
    )
    assert got == 404


def test_fields_project_the_public_schema_inside_the_scope(port: int) -> None:
    got, _, body = call(port, "GET", "/pick?fields=username", b"", ALICE)
    assert got == 200
    assert json.loads(body)["items"] == [{"username": "a"}]
    assert call(port, "GET", "/pick?fields=password", b"", ALICE)[0] == 422
    assert json.loads(call(port, "GET", "/pick?fields=id", b"", BOB)[2])["items"] == []
    assert call(port, "GET", f"/pick/{ALICE_ROW}?fields=id", b"", BOB)[0] == 404
