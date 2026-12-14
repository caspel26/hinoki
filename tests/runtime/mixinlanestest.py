"""Tenant scope, a domain action, a child resource and soft delete with restore
answer the same on a Kiso and a Granian worker."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki.db import Database
from hinoki.orm import use_database
from hinoki.orm.migrations import create_table_sql, table_state
from tests.crudactionstest import (
    DOC,
    FOLDER,
    M_B,
    T_A,
    T_B,
    TEAM_A,
    TEAM_B,
    Doc,
    Folder,
    Member,
    Team,
    Ticket,
    bearer,
)
from tests.runtime.adminworkerstest import call, stop
from tests.runtime.crudlanestest import wait_listening
from tests.runtime.harness import free_port

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.runtime


async def seed(url: str) -> None:
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Ticket, Team, Member, Folder, Doc):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Ticket.acreate(id=T_A, tenant_id="t-a")
            await Ticket.acreate(id=T_B, tenant_id="t-b")
            await Team.acreate(id=TEAM_A, tenant_id="t-a", name="a")
            await Team.acreate(id=TEAM_B, tenant_id="t-b", name="b")
            await Member.acreate(id=M_B, team_id=TEAM_B)
            await Folder.acreate(id=FOLDER, tenant_id="t-a")
            await Doc.acreate(id=DOC, folder_id=FOLDER)
    finally:
        database.close()


@pytest.fixture(params=["kiso", "granian"])
def port(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[int]:
    url = f"sqlite://{tmp_path / 'mixins.sqlite3'}"
    asyncio.run(seed(url))
    chosen = free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "hinoki",
            "serve",
            "tests.mixinserve:app",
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


def status(port: int, method: str, path: str, tenant: str, body: bytes = b"") -> int:
    headers = {**bearer(tenant), "content-type": "application/json"}
    return call(port, method, path, body, headers)[0]


def test_the_action_is_scoped_and_runs_once(port: int) -> None:
    assert status(port, "POST", f"/tickets/{T_B}/close", "t-a") == 404
    assert status(port, "POST", f"/tickets/{T_A}/close", "t-a") == 200
    assert status(port, "POST", f"/tickets/{T_A}/close", "t-a") == 409


def test_the_child_follows_its_parent_tenant(port: int) -> None:
    body = json.dumps({"team_id": str(TEAM_B)}).encode()
    assert status(port, "POST", "/members", "t-a", body) == 422
    assert status(port, "DELETE", f"/members/{M_B}", "t-a") == 404


def test_delete_and_restore_follow_the_tenant(port: int) -> None:
    assert status(port, "DELETE", f"/folders/{FOLDER}", "t-a") == 204
    assert status(port, "GET", f"/docs/{DOC}", "t-a") == 404
    assert status(port, "POST", f"/folders/{FOLDER}/restore", "t-b") == 404
    assert status(port, "POST", f"/folders/{FOLDER}/restore", "t-a") == 200
    assert status(port, "GET", f"/docs/{DOC}", "t-a") == 200


def test_audit_phases_on_a_worker(port: int) -> None:
    assert status(port, "DELETE", f"/audit-inside/{T_A}", "t-a") == 500
    assert status(port, "GET", f"/tickets/{T_A}", "t-a") == 200
    assert status(port, "DELETE", f"/audit-after/{T_A}", "t-a") == 204
    assert status(port, "GET", f"/tickets/{T_A}", "t-a") == 404
