"""Plain ``def`` after_commit handlers while sync handlers hold every thread."""

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from hinoki import Hinoki, events, http
from hinoki.blocking import run_sync
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.executor import SyncExecutor
from hinoki.settings import AppSettings, EventsSettings
from hinoki.testing import ASGIClient

WRITES = 10


@dataclass(frozen=True)
class Noted:
    depth: int


class Parcel(Model, table="event_parcels"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    name: str


class Labelled(Model, table="event_parcels"):
    """A parcel whose plain ``def`` hook runs on the model hook threads."""

    id: UUID = field(primary_key=True, default_factory=uuid4)
    name: str

    def after_create(self) -> None:
        run_sync(events.emit(Noted(1)))


@pytest.fixture
async def url(tmp_path: Path) -> str:
    address = f"sqlite://{tmp_path / 'threads.sqlite3'}"
    opened = await Database.connect(address, max_size=1)
    try:
        await opened.aexecute(
            "CREATE TABLE event_parcels (id blob primary key, name text not null)"
        )
    finally:
        opened.close()
    return address


def application(
    handlers: events.Handlers, *routes: Callable[..., object], workers: int = 2
) -> Hinoki:
    return Hinoki(
        events=[handlers],
        include=list(routes),
        runtime=RuntimeConfig(sync_workers=workers, sync_queue=64),
        settings=AppSettings(events=EventsSettings(handler_timeout=2)),
    )


async def post_all(app: Hinoki, path: str) -> list[int]:
    async with ASGIClient(app) as client:
        replies = await asyncio.gather(*(client.post(path) for _ in range(WRITES)))
    return [reply.status for reply in replies]


async def test_sync_writes_deliver_to_sync_handlers(url: str) -> None:
    seen: list[str] = []
    handlers = events.Handlers()

    @handlers.after_commit(events.Created[Parcel])
    def record(event: events.Created[Parcel]) -> None:
        seen.append(event.instance.name)

    @http.post("/parcels")
    def add() -> None:
        Parcel.create(name="box")

    app = application(handlers, add)
    app.install(DatabaseModule(url, max_size=2))
    assert await post_all(app, "/parcels") == [204] * WRITES
    assert len(seen) == WRITES
    assert app.events.stats() == {("Created[Parcel]", "after_commit", "ok"): WRITES}


async def test_sync_handlers_nest_to_the_depth_limit() -> None:
    seen: list[int] = []
    handlers = events.Handlers()

    @handlers.after_commit(Noted)
    def chain(event: Noted) -> None:
        seen.append(event.depth)
        if event.depth < 4:
            run_sync(events.emit(Noted(event.depth + 1)))

    @http.post("/noted")
    def noted() -> None:
        run_sync(events.emit(Noted(1)))

    app = application(handlers, noted)
    assert await post_all(app, "/noted") == [204] * WRITES
    assert sorted(seen) == sorted([1, 2, 3, 4] * WRITES)
    assert app.events.stats() == {("Noted", "after_commit", "ok"): 4 * WRITES}


async def test_async_emit_while_sync_handlers_hold_every_thread() -> None:
    seen: list[int] = []
    handlers = events.Handlers()
    holding = threading.Barrier(3)

    @handlers.after_commit(Noted)
    def record(event: Noted) -> None:
        seen.append(event.depth)

    @http.post("/held")
    def held() -> None:
        holding.wait(timeout=5)
        holding.wait(timeout=5)
        run_sync(events.emit(Noted(1)))

    @http.post("/async")
    async def direct() -> None:
        await events.emit(Noted(2))

    app = application(handlers, held, direct)
    async with ASGIClient(app) as client:
        blocked = [asyncio.create_task(client.post("/held")) for _ in range(2)]
        await asyncio.to_thread(holding.wait, 5)
        queued = asyncio.create_task(client.post("/async"))
        await asyncio.sleep(0.1)  # its handler is now queued behind the two
        await asyncio.to_thread(holding.wait, 5)
        replies = await asyncio.gather(*blocked, queued)
    assert [reply.status for reply in replies] == [204] * 3
    assert sorted(seen) == [1, 1, 2]
    assert app.events.stats() == {("Noted", "after_commit", "ok"): 3}


async def test_nested_threads_are_drained_and_closed_with_their_executor() -> None:
    release = threading.Event()
    executor = SyncExecutor(1, 0)
    with pytest.raises(RuntimeError, match="not running"):
        await executor.run_nested(release.set)
    async with executor:
        waiting = asyncio.create_task(executor.run_nested(release.wait, 5))
        await asyncio.sleep(0.05)
        asyncio.get_running_loop().call_later(0.05, release.set)
        await executor.drain(5)
        assert await waiting is True
        assert executor.in_flight == 0
    with pytest.raises(RuntimeError, match="not running"):
        await executor.run_nested(release.set)


async def test_atomic_sync_writes_do_not_starve_handlers_that_write(url: str) -> None:
    handlers = events.Handlers()

    @handlers.after_commit(events.Created[Parcel])
    def copy(event: events.Created[Parcel]) -> None:
        if event.instance.name == "box":
            Parcel.create(name="copy")

    @http.post("/atomic", atomic=True)
    def add() -> None:
        Parcel.create(name="box")

    app = application(handlers, add)
    app.install(DatabaseModule(url, max_size=1))
    assert await post_all(app, "/atomic") == [204] * WRITES
    assert app.events.stats() == {("Created[Parcel]", "after_commit", "ok"): 2 * WRITES}


def test_a_blocking_session_delivers_to_sync_handlers() -> None:
    seen: list[int] = []
    handlers = events.Handlers()

    @handlers.after_commit(Noted)
    def record(event: Noted) -> None:
        seen.append(event.depth)

    app = application(handlers)
    with app.blocking():
        run_sync(events.emit(Noted(1)))
    assert seen == [1]
    assert app.events.stats() == {("Noted", "after_commit", "ok"): 1}


async def test_sync_handlers_emitted_from_def_model_hooks(url: str) -> None:
    seen: list[str] = []
    handlers = events.Handlers()

    @handlers.after_commit(Noted)
    def noted(event: Noted) -> None:
        seen.append("noted")

    @handlers.after_commit(events.Created[Labelled])
    def created(event: events.Created[Labelled]) -> None:
        seen.append("created")

    @http.post("/labelled")
    def add() -> None:
        Labelled.create(name="box")

    app = application(handlers, add)
    app.install(DatabaseModule(url, max_size=2))
    assert await post_all(app, "/labelled") == [204] * WRITES
    assert sorted(seen) == ["created"] * WRITES + ["noted"] * WRITES
    assert {key[2] for key in app.events.stats()} == {"ok"}
