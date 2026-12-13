"""Plain ``def`` model hooks run off the event loop."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hinoki import Hinoki, db, http
from hinoki.cache import CacheModule, MemoryCache, ValueRecord, use_cache
from hinoki.core import UniqueViolation
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ModelError
from hinoki.orm import Model, current_database, field, use_database
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.runtime.hookthreads import MAX_HOOK_DEPTH
from hinoki.testing import ASGIClient

marks = ValueRecord[str]("marks", ttl=60)


class HookLog(Model, table="hook_log"):
    id: int = field(primary_key=True)
    note: str = ""


class HookParent(Model, table="hook_parent"):
    id: int = field(primary_key=True)
    name: str = ""
    seen: ClassVar[list[object]] = []

    def before_save(self) -> None:
        type(self).seen.append(threading.current_thread() is threading.main_thread())
        self.name = self.name.strip()
        type(self).seen.append(HookParent.all().count())
        marks.set(str(self.id), "before")

    def after_create(self) -> None:
        with db.atomic():
            HookLog.create(id=self.id, note=marks.get(str(self.id)) or "")
        self.after_commit(lambda: type(self).seen.append("committed"))
        if self.name == "fail":
            raise LookupError("after the nested write")


class Chain(Model, table="hook_chain"):
    id: int = field(primary_key=True)

    def after_create(self) -> None:
        Chain.create(id=self.id + 1)


class Slow(Model, table="hook_slow"):
    id: int = field(primary_key=True)
    release: ClassVar[threading.Event] = threading.Event()
    refused: ClassVar[list[str]] = []

    def before_save(self) -> None:
        type(self).release.wait(5)
        try:
            Slow.all().count()
        except RuntimeError as error:
            type(self).refused.append(str(error))
            raise


class Audited(Model, table="hook_audited"):
    id: int = field(primary_key=True)

    async def after_create(self) -> None:
        await HookLog.acreate(id=self.id, note="audit")
        if self.id == 2:
            raise LookupError("child refused")


class Catching(Model, table="hook_catching"):
    id: int = field(primary_key=True)

    def after_create(self) -> None:
        with contextlib.suppress(LookupError):
            Audited.create(id=2)
        with contextlib.suppress(UniqueViolation):
            Audited.create(id=1)
            Audited.create(id=1)


class Tolerant(Model, table="hook_tolerant"):
    id: int = field(primary_key=True)

    def after_create(self) -> None:
        with contextlib.suppress(LookupError):
            Audited.create(id=2)


MODELS: tuple[type[Model], ...] = (
    HookLog,
    HookParent,
    Chain,
    Slow,
    Audited,
    Catching,
    Tolerant,
)


async def create_tables(database: Database) -> None:
    for model in MODELS:
        await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")
        await database.aexecute(
            create_table_sql(model.__table__, table_state(model), database.dialect)
        )


POSTGRES = os.environ.get("HINOKI_TEST_DATABASE_URL")


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(
                POSTGRES is None, reason="HINOKI_TEST_DATABASE_URL is not set"
            ),
        ),
    ]
)
async def database(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Database]:
    url = f"sqlite:///{tmp_path / 'hooks.db'}"
    if request.param == "postgres":
        assert POSTGRES is not None
        url = POSTGRES
    opened = await Database.connect(url, max_size=2)
    await create_tables(opened)
    HookParent.seen.clear()
    with use_database(opened), use_cache(MemoryCache()):
        yield opened
    opened.close()


async def test_a_def_hook_uses_blocking_calls(database: Database) -> None:
    await HookParent(id=1, name="  a ").asave()
    assert (await HookParent.aget(id=1)).name == "a"
    assert (await HookLog.aget(id=1)).note == "before"
    assert HookParent.seen == [False, 0, "committed"]


async def test_a_failing_hook_rolls_back_the_nested_write(database: Database) -> None:
    with pytest.raises(LookupError):
        await HookParent(id=2, name="fail").asave()
    assert await HookParent.all().acount() == 0
    assert await HookLog.all().acount() == 0
    assert "committed" not in HookParent.seen


async def test_hooks_nested_too_deep_are_refused(database: Database) -> None:
    with pytest.raises(ModelError, match=f"deeper than {MAX_HOOK_DEPTH}"):
        await Chain(id=1).asave()
    assert await Chain.all().acount() == 0


async def test_cancelling_the_write_stops_the_hook(database: Database) -> None:
    Slow.release.clear()
    Slow.refused.clear()
    write = asyncio.create_task(Slow(id=1).asave())
    await asyncio.sleep(0.1)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write
    Slow.release.set()
    async with asyncio.timeout(5):
        while not Slow.refused:
            await asyncio.sleep(0.01)
    assert Slow.refused == ["the request ended; blocking calls are refused"]
    assert await Slow.all().acount() == 0


async def test_more_sync_handlers_than_threads_do_not_deadlock(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'busy.db'}"
    opened = await Database.connect(url)
    await create_tables(opened)
    opened.close()
    ids = iter(range(100, 200))

    @http.post("/write")
    def write() -> dict[str, Any]:
        HookParent.create(id=next(ids), name="x")
        return {"database": current_database().dialect}

    app = Hinoki(
        include=[write], modules=[DatabaseModule(url), CacheModule(MemoryCache())]
    )
    async with ASGIClient(app) as client:
        async with asyncio.timeout(30):
            replies = await asyncio.gather(*(client.post("/write") for _ in range(40)))
    assert [reply.status for reply in replies] == [200] * 40


async def test_a_caught_nested_write_rolls_back_alone(database: Database) -> None:
    await Catching(id=1).asave()
    assert await Catching.all().acount() == 1
    assert [row.id for row in await Audited.all()] == [1]
    assert [row.id for row in await HookLog.all()] == [1]


def test_a_script_saves_a_model_with_a_def_hook(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'script.db'}"

    async def prepare() -> None:
        opened = await Database.connect(url)
        await create_tables(opened)
        opened.close()

    asyncio.run(prepare())
    app = Hinoki(modules=[DatabaseModule(url), CacheModule(MemoryCache())])
    with app.blocking():
        Catching(id=1).save()
        assert Catching.all().count() == 1
        assert [row.id for row in Audited.all().list()] == [1]
        assert [row.id for row in HookLog.all().list()] == [1]


@pytest.mark.parametrize("scope", ["route", "block"])
async def test_a_hook_write_joins_a_sync_handlers_transaction(
    tmp_path: Path, scope: str
) -> None:
    url = f"sqlite:///{tmp_path / 'joined.db'}"
    opened = await Database.connect(url)
    await create_tables(opened)
    opened.close()

    @http.post("/route", atomic=True)
    def route() -> None:
        Tolerant(id=1).save()

    @http.post("/block")
    def block() -> None:
        with db.atomic():
            Tolerant(id=1).save()

    @http.get("/audited")
    def audited() -> dict[str, int]:
        return {"rows": Audited.all().count()}

    app = Hinoki(
        include=[route, block, audited],
        modules=[DatabaseModule(url), CacheModule(MemoryCache())],
    )
    async with ASGIClient(app) as client:
        assert (await client.post(f"/{scope}")).status < 300
        rows = json.loads((await client.get("/audited")).raw)["rows"]
    # Inside the handler's transaction the caught insert of id 2 is not undone.
    assert rows == 1
