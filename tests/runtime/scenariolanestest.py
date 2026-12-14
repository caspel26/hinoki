"""The same scenarios on the in-process client, Kiso and Granian, with a disposable
Postgres, a disposable Redis and a fake HTTP service that records its calls:
an ownership refusal, a database rollback and a Redis failure after the commit.

Needs ``HINOKI_TEST_DATABASE_URL`` (Postgres) and ``HINOKI_TEST_REDIS_URL``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hinoki.cache import RedisCache
from hinoki.db import Database
from hinoki.testing import SyncClient
from tests.runtime.adminworkerstest import call, stop
from tests.runtime.harness import free_port
from tests.scenarioapp import HOST, build

DATABASE = os.environ.get("HINOKI_TEST_DATABASE_URL")
REDIS = os.environ.get("HINOKI_TEST_REDIS_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = [
    pytest.mark.runtime,
    pytest.mark.skipif(
        DATABASE is None or REDIS is None,
        reason="HINOKI_TEST_DATABASE_URL and HINOKI_TEST_REDIS_URL are required",
    ),
]
AUTH = {"x-api-key": "token-alice", "host": HOST}
LANES = ["asgi", "kiso", "granian"]


class Recorder(BaseHTTPRequestHandler):
    calls: ClassVar[list[dict[str, Any]]] = []
    billing_status = 200

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        type(self).calls.append({"path": self.path, "body": json.loads(body or b"{}")})
        status = type(self).billing_status if self.path == "/billing" else 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: Any) -> None:
        return None


@pytest.fixture
def fake() -> Iterator[HTTPServer]:
    Recorder.calls = []
    Recorder.billing_status = 200
    server = HTTPServer(("127.0.0.1", 0), Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def run[T](coro: Awaitable[T]) -> T:
    return asyncio.run(coro)  # type: ignore[arg-type]


async def rows(sql: str) -> list[dict[str, Any]]:
    assert DATABASE is not None
    database = await Database.connect(DATABASE, max_size=1)
    try:
        return [dict(row) for row in await database.afetch(sql)]
    finally:
        database.close()


@pytest.fixture
def tables() -> Iterator[None]:
    assert DATABASE is not None

    async def reset(*, seed: bool) -> None:
        database = await Database.connect(DATABASE, max_size=1)
        try:
            await database.aexecute("DROP TABLE IF EXISTS scenario_notes")
            if seed:
                await database.aexecute(
                    "CREATE TABLE scenario_notes (id text primary key, owner text,"
                    " title text, archived boolean)"
                )
                await database.aexecute(
                    "INSERT INTO scenario_notes VALUES "
                    "('bobs', 'bob', 'private', false)"
                )
        finally:
            database.close()

    run(reset(seed=True))
    yield
    run(reset(seed=False))


Send = Callable[..., tuple[int, Any]]


@pytest.fixture(params=LANES)
def lane(
    request: pytest.FixtureRequest,
    fake: HTTPServer,
    tables: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[str], contextlib.AbstractContextManager[Send]]:
    """A factory that opens the lane against a Redis URL (live or closed)."""
    fake_url = f"http://127.0.0.1:{fake.server_port}"
    monkeypatch.setenv("SCENARIO_DB_URL", DATABASE or "")
    monkeypatch.setenv("SCENARIO_FAKE_URL", fake_url)

    @contextlib.contextmanager
    def open_lane(redis_url: str) -> Iterator[Send]:
        monkeypatch.setenv("SCENARIO_REDIS_URL", redis_url)
        if request.param == "asgi":
            with SyncClient(build()) as client:

                def send(method: str, path: str, **kw: Any) -> tuple[int, Any]:
                    reply = client.request(method, path, **kw)
                    return reply.status, reply.body

                yield send
            return
        port = free_port()
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "hinoki",
                "serve",
                "tests.scenarioserve:app",
                "--server",
                request.param,
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=os.environ.copy(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            wait_listening(port)

            def send(method: str, path: str, **kw: Any) -> tuple[int, Any]:
                body = json.dumps(kw["json"]).encode() if "json" in kw else b""
                headers = {**kw.get("headers", {}), "content-type": "application/json"}
                status, _, text = call(port, method, path, body, headers)
                return status, json.loads(text) if text else None

            yield send
        finally:
            stop(process)

    return open_lane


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


def closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"redis://127.0.0.1:{sock.getsockname()[1]}"


def test_another_users_row_is_refused_and_nothing_is_called(
    lane: Callable[..., Any], fake: HTTPServer
) -> None:
    with lane(REDIS) as send:
        status, _ = send("POST", "/notes/bobs/archive", headers=AUTH)
    assert status == 404
    assert [
        r["archived"] for r in run(rows("SELECT archived FROM scenario_notes"))
    ] == [False]
    assert Recorder.calls == []


def test_a_refused_charge_rolls_the_insert_back(
    lane: Callable[..., Any], fake: HTTPServer
) -> None:
    Recorder.billing_status = 500
    with lane(REDIS) as send:
        status, body = send(
            "POST", "/notes", headers=AUTH, json={"id": "n1", "title": "t"}
        )
    assert status == 502 and body["error"] == "billing_refused"
    assert run(rows("SELECT id FROM scenario_notes WHERE id = 'n1'")) == []
    assert [c["path"] for c in Recorder.calls] == ["/billing"]


def test_a_redis_failure_after_the_commit_keeps_the_row(
    lane: Callable[..., Any], fake: HTTPServer
) -> None:
    with lane(closed_port_url()) as send:
        status, body = send("POST", "/notes/c1/publish", headers=AUTH)
    assert status == 503 and body["error"] == "cache_unavailable"
    assert [
        r["id"] for r in run(rows("SELECT id FROM scenario_notes WHERE id = 'c1'"))
    ] == ["c1"]


def test_a_live_redis_holds_the_value_with_a_ttl(
    lane: Callable[..., Any], fake: HTTPServer
) -> None:
    assert REDIS is not None
    with lane(REDIS) as send:
        status, _ = send("POST", "/notes/c2/publish", headers=AUTH)
    assert status == 201

    async def read() -> tuple[bytes | None, float | None]:
        cache = RedisCache(REDIS)
        try:
            return await cache.aget_bytes("note:c2"), await cache.attl("note:c2")
        finally:
            await cache.adelete("note:c2")
            await cache.aclose()

    value, ttl = run(read())
    assert value == b"synthetic" and ttl is not None and 0 < ttl <= 60
