"""atomic=True end to end against a disposable PostgreSQL (skipped without one)."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import ClassVar

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.db import Database, DatabaseError, DatabaseModule, UniqueViolation
from hinoki.errors import Conflict
from hinoki.http.request import Request
from hinoki.modules import Module, ModuleContext
from hinoki.runtime import RuntimeConfig
from tests.harness import Client, Pool

URL = os.environ.get("HINOKI_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
)
TABLE = "tx_items"
JSON = "application/json"


class Item(Schema):
    name: str


class Holder(Module):
    """Remembers the worker's Database so module-level handlers can use it."""

    name = "holder"
    requires = (DatabaseModule,)
    current: ClassVar[list[Database]] = []

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        self.current.append(ctx.get(Database))
        yield


def database() -> Database:
    return Holder.current[-1]


@http.post("/ok", status=201, atomic=True)
async def create_ok(request: Request, data: Item) -> dict[str, str]:
    await database().aexecute(f"INSERT INTO {TABLE} (name) VALUES ($1)", data.name)  # noqa: S608
    return {"name": data.name}


@http.post("/crash", atomic=True)
async def create_then_crash(request: Request, data: Item) -> dict[str, str]:
    await database().aexecute(f"INSERT INTO {TABLE} (name) VALUES ($1)", data.name)  # noqa: S608
    raise RuntimeError("secret failure")


@http.post("/conflict", atomic=True)
async def create_then_conflict(request: Request, data: Item) -> dict[str, str]:
    await database().aexecute(f"INSERT INTO {TABLE} (name) VALUES ($1)", data.name)  # noqa: S608
    raise Conflict("Already there.", code="already_there")


@http.post("/duplicate", atomic=True)
async def create_duplicate(request: Request, data: Item) -> dict[str, str]:
    sql = f"INSERT INTO {TABLE} (name) VALUES ($1)"  # noqa: S608
    await database().aexecute(sql, data.name)
    await database().aexecute(sql, data.name)
    return {}


@http.post("/swallow", atomic=True)
async def swallow_database_error(request: Request, data: Item) -> dict[str, str]:
    """Catches a constraint error and returns normally: the commit must fail."""
    sql = f"INSERT INTO {TABLE} (name) VALUES ($1)"  # noqa: S608
    await database().aexecute(sql, data.name)
    with suppress(UniqueViolation):
        await database().aexecute(sql, data.name)
    return {"name": data.name}


@http.post("/slow", atomic=True)
async def create_slow(request: Request, data: Item) -> dict[str, str]:
    await database().aexecute(f"INSERT INTO {TABLE} (name) VALUES ($1)", data.name)  # noqa: S608
    await database().afetch("SELECT pg_sleep(5)")
    return {}


@http.get("/count")
async def count(request: Request) -> dict[str, int]:
    rows = await database().afetch(f"SELECT count(*)::int AS c FROM {TABLE}")  # noqa: S608
    return {"count": rows[0]["c"]}


@http.post("/no-db", atomic=True)
async def needs_database(request: Request) -> None: ...


def make_app(**runtime: float) -> Hinoki:
    assert URL is not None
    app = Hinoki(runtime=RuntimeConfig(**runtime))  # type: ignore[arg-type]
    app.include(create_ok, create_then_crash, create_then_conflict, create_duplicate)
    app.include(create_slow, count, swallow_database_error)
    app.install(DatabaseModule(URL, max_size=3, wait=0.5), Holder())
    return app


@pytest.fixture(autouse=True)
async def table() -> AsyncIterator[None]:
    assert URL is not None
    admin = await Database.connect(URL, max_size=1)
    await admin.aexecute(f"DROP TABLE IF EXISTS {TABLE}")
    await admin.aexecute(f"CREATE TABLE {TABLE} (name text PRIMARY KEY)")
    Holder.current.clear()
    yield
    await admin.aexecute(f"DROP TABLE IF EXISTS {TABLE}")
    admin.close()


async def rows(pool: Pool) -> int:
    client = pool.clients[0]
    return int((await client.request("GET", "/count")).body["count"])


async def test_a_successful_action_commits(pool: Pool) -> None:
    client = await pool.start(make_app())
    reply = await client.request("POST", "/ok", b'{"name": "a"}', content_type=JSON)
    assert reply.status == 201
    assert await rows(pool) == 1


async def test_an_unexpected_error_rolls_back_and_does_not_leak(pool: Pool) -> None:
    client = await pool.start(make_app())
    reply = await client.request("POST", "/crash", b'{"name": "a"}', content_type=JSON)
    assert reply.status == 500
    assert "secret" not in str(reply.body)
    assert await rows(pool) == 0


async def test_a_public_error_still_rolls_back_before_translation(pool: Pool) -> None:
    client = await pool.start(make_app())
    reply = await client.request(
        "POST", "/conflict", b'{"name": "a"}', content_type=JSON
    )
    assert (reply.status, reply.body["error"]) == (409, "already_there")
    assert await rows(pool) == 0


async def test_a_database_constraint_error_rolls_back_the_whole_action(
    pool: Pool,
) -> None:
    app = make_app()
    app.errors.handle(UniqueViolation)(unique_to_conflict)
    client = await pool.start(app)
    reply = await client.request(
        "POST", "/duplicate", b'{"name": "a"}', content_type=JSON
    )
    assert (reply.status, reply.body["error"]) == (409, "unique_conflict")
    assert await rows(pool) == 0


def unique_to_conflict(error: UniqueViolation) -> Conflict:
    return Conflict("A unique value is already in use.", code="unique_conflict")


async def test_a_request_timeout_rolls_back_and_the_worker_keeps_serving(
    pool: Pool,
) -> None:
    client = await pool.start(make_app(request_timeout=0.3))
    reply = await client.request("POST", "/slow", b'{"name": "a"}', content_type=JSON)
    assert reply.status == 504
    await asyncio.sleep(0.1)
    assert await rows(pool) == 0
    assert (await client.request("GET", "/count")).status == 200


async def test_transaction_without_a_database_fails_startup() -> None:
    app = Hinoki()
    app.include(needs_database)
    client = Client(app.asgi())
    assert await client.lifespan_event("startup") == "lifespan.startup.failed"


async def test_a_swallowed_database_error_never_becomes_a_2xx(pool: Pool) -> None:
    client = await pool.start(make_app())
    reply = await client.request(
        "POST", "/swallow", b'{"name": "a"}', content_type=JSON
    )
    assert reply.status == 500
    assert await rows(pool) == 0


async def test_nested_cancellation_preserves_timeout() -> None:
    assert URL is not None
    db = await Database.connect(URL, max_size=1)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1), db.atomic(), db.atomic():
                await db.afetch("SELECT pg_sleep(2)::text AS waited")
    finally:
        db.close()


async def cancelled_with_busy_savepoint(db: Database) -> None:
    async with db.atomic(), asyncio.TaskGroup() as tasks:
        with pytest.raises(TimeoutError):
            await timeout_with_child(db, tasks)


async def timeout_with_child(db: Database, tasks: asyncio.TaskGroup) -> None:
    async with asyncio.timeout(None) as timer, db.atomic():
        await db.aexecute("INSERT INTO tx_cancelled VALUES (1)")
        tasks.create_task(db.afetch("SELECT pg_sleep(0.4)::text"))
        timer.reschedule(asyncio.get_running_loop().time() + 0.1)
        await asyncio.sleep(2)


async def test_failed_cancel_cleanup_prevents_outer_commit() -> None:
    assert URL is not None
    db = await Database.connect(URL, max_size=1)
    try:
        await db.aexecute("CREATE TEMP TABLE tx_cancelled (n integer)")
        with pytest.raises(DatabaseError, match="savepoint"):
            await cancelled_with_busy_savepoint(db)
        assert not await db.afetch("SELECT n FROM tx_cancelled")
    finally:
        db.close()
