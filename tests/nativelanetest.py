"""The native lane serves provable ``async def`` handlers without an asyncio
task. The asyncio path (``native_dispatch=False``) is the oracle: both must
answer every request alike."""

import asyncio
import contextvars
import functools
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest

from hinoki import API, Access, Caller, Hinoki, Schema, context, core, http
from hinoki.auth import APIKeyAuth, BearerAuth
from hinoki.cli.routes import lanes_of
from hinoki.context import request_id
from hinoki.crypto import JWKSSource, JWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.errors import TooManyRequests
from hinoki.http import Query
from hinoki.http.clients import HTTPClient
from hinoki.modules import Module, ModuleContext
from hinoki.orm import Model, OnDelete, field, foreign_key
from hinoki.orm.options import table
from hinoki.orm.relations import Related
from hinoki.ratelimit import MemoryLimits, RateLimit, RateLimitContext
from hinoki.renderers import HTMLRenderer, JSONRenderer
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativelane import (
    NativeLane,
    Run,
    build_native_body,
    guard_task_refusal,
    lane_refusal,
    provider_refusal,
    resume,
    timeout_response,
)
from hinoki.runtime.nativeproof import is_context_free, own_code_refusal
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.responses import NO_PAYLOAD, Response
from hinoki.runtime.servercore import stock_owner
from hinoki.sessions import SessionAuth
from tests.kisoservertest import Received, fetch
from tests.providers import TOKENS, TokenAuth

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
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "postgres":
        assert POSTGRES is not None
        return POSTGRES
    return f"sqlite://{tmp_path / 'lane.sqlite3'}"


@table("lane_notes")
class LaneNote(Model):
    id: int = field(primary_key=True)
    title: str


@table("lane_writers")
class LaneWriter(Model):
    id: int = field(primary_key=True)
    name: str


@table("lane_pieces")
class LanePiece(Model):
    id: int = field(primary_key=True)
    writer_id: int | None = foreign_key(
        LaneWriter, on_delete=OnDelete.SET_NULL, default=None
    )
    title: str
    writer: ClassVar[Related[LaneWriter | None]]


class Holder(Module):
    name = "lane-holder"
    requires: ClassVar[tuple[type[Module], ...]] = (DatabaseModule,)
    current: ClassVar[list[Database]] = []

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        database = ctx.get(Database)
        await database.aexecute(
            "create table if not exists lane_notes "
            "(id integer primary key, title text not null)"
        )
        await database.aexecute("delete from lane_notes")
        await database.aexecute(
            "insert into lane_notes (id, title) "
            "values (1, 'one'), (2, 'two'), (3, 'three')"
        )
        await self.writers(database)
        self.current.append(database)
        yield

    @staticmethod
    async def writers(database: Database) -> None:
        await database.aexecute(
            "create table if not exists lane_writers "
            "(id integer primary key, name text not null)"
        )
        await database.aexecute(
            "create table if not exists lane_pieces (id integer primary key, "
            "writer_id integer references lane_writers (id), title text not null)"
        )
        await database.aexecute("delete from lane_pieces")
        await database.aexecute("delete from lane_writers")
        await database.aexecute("insert into lane_writers (id, name) values (1, 'ann')")
        await database.aexecute(
            "insert into lane_pieces (id, writer_id, title) "
            "values (1, 1, 'first'), (2, null, 'orphan'), (3, 1, 'third')"
        )


@http.get("/lane/note/{id}")
async def note(id: int) -> dict[str, Any]:
    found = await LaneNote.aget(id=id)
    return {"id": found.id, "title": found.title}


def shown_piece(found: LanePiece) -> dict[str, Any]:
    writer = found.writer
    return {
        "id": found.id,
        "title": found.title,
        "writer": None if writer is None else writer.name,
    }


@http.get("/lane/piece/{id}")
async def piece(id: int) -> dict[str, Any]:
    found = await LanePiece.filter(id=id).select_related("writer").aget()
    return shown_piece(found)


@http.get("/lane/pieces")
async def pieces(limit: int = 5) -> list[dict[str, Any]]:
    rows = await LanePiece.all().select_related("writer").order_by("-id").limit(limit)
    return [shown_piece(row) for row in rows]


@http.get("/lane/notes")
async def notes(limit: int = 2) -> list[dict[str, Any]]:
    rows = await LaneNote.all().order_by("id").limit(limit)
    return [{"id": row.id, "title": row.title} for row in rows]


@http.get("/lane/count")
async def count() -> dict[str, int]:
    return {"count": await LaneNote.all().acount()}


@http.get("/lane/pure")
async def pure() -> dict[str, str]:
    return {"hello": "lane"}


@http.get("/lane/context")
async def seen_context() -> dict[str, str]:
    return {"request_id": request_id.get() or ""}


@http.get("/lane/boom")
async def boom() -> dict[str, str]:
    raise ValueError("boom")


@http.get("/lane/not-found")
async def missing() -> dict[str, str]:
    return {"title": (await LaneNote.aget(id=404)).title}


@http.get("/lane/sleep")
async def sleeping() -> dict[str, str]:
    await asyncio.sleep(0.01)
    return {"slept": "yes"}


@http.get("/lane/sync")
def plain() -> dict[str, str]:
    return {"plain": "sync"}


class SlowTokens(TokenAuth):
    """A provider that waits on asyncio, so the guard hands the coroutine over."""

    async def resolve_token(self, token: str) -> Caller[str] | None:
        await asyncio.sleep(0.001)
        return await super().resolve_token(token)


class RefuseAll:
    async def check(self, context: RateLimitContext) -> None:
        raise TooManyRequests(7)


class RefuseSync:
    def check(self, context: RateLimitContext) -> None:
        raise TooManyRequests(3)


class Search(Schema):
    below: int = 10


STAFF = Access(auth=TokenAuth(), permissions=["posts:write"])


@http.get("/lane/guarded/{id}", access=STAFF)
async def guarded(id: int, who: Caller[str]) -> dict[str, Any]:
    found = await LaneNote.aget(id=id)
    return {"id": found.id, "title": found.title, "who": who.id}


@http.get("/lane/slow-auth", access=Access(auth=SlowTokens()))
async def slow_auth(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/lane/limited", rate_limit=RefuseAll())
async def limited() -> dict[str, str]:
    return {"ran": "yes"}


@http.get("/lane/limited-sync", rate_limit=RefuseSync())
async def limited_sync() -> dict[str, str]:
    return {"ran": "yes"}


@http.get("/lane/search")
async def search(filters: Query[Search]) -> dict[str, int]:
    rows = await LaneNote.all().order_by("id").limit(filters.below)
    return {"count": len(rows)}


@http.get("/lane/negotiated", renderers=[JSONRenderer(), HTMLRenderer()])
async def negotiated() -> str:
    return "<p>hello</p>"


class NewNote(Schema):
    title: str
    rank: int = 1


@http.post("/lane/echo", status=201)
async def echo(data: NewNote) -> dict[str, Any]:
    return {
        "title": data.title,
        "rank": data.rank,
        "total": await LaneNote.all().acount(),
    }


@http.put("/lane/note/{id}")
async def replace(id: int, data: NewNote) -> dict[str, Any]:
    found = await LaneNote.aget(id=id)
    return {"id": found.id, "was": found.title, "now": data.title}


@http.patch("/lane/guarded/{id}", access=STAFF)
async def amend(id: int, data: NewNote, who: Caller[str]) -> dict[str, Any]:
    return {"id": id, "title": data.title, "who": who.id}


@http.query("/lane/find")
async def find(data: NewNote) -> dict[str, Any]:
    return {"title": data.title, "total": await LaneNote.all().acount()}


@http.get("/lane/atomic/{id}", atomic=True)
async def atomic_read(id: int) -> dict[str, Any]:
    found = await LaneNote.aget(id=id)
    return {"id": found.id, "open": Holder.current[-1].active() is not None}


@http.post("/lane/atomic", status=201, atomic=True)
async def atomic_write(data: NewNote) -> dict[str, Any]:
    return {"title": data.title, "open": Holder.current[-1].active() is not None}


@http.post("/lane/limited-body", status=201, rate_limit=RefuseAll())
async def limited_body(data: NewNote) -> dict[str, str]:
    return {"title": data.title}


class Rename(Schema):
    title: str


@http.post("/lane/write/{id}", status=201)
async def write_create(id: int, data: Rename) -> dict[str, Any]:
    created = await LaneNote.acreate(id=id, title=data.title)
    return {"id": created.id, "title": created.title}


@http.put("/lane/write/{id}")
async def write_rename(id: int, data: Rename) -> dict[str, Any]:
    updated = await LaneNote.aupdate(id=id, title=data.title)
    return {"id": updated.id, "title": updated.title}


@http.delete("/lane/write/{id}")
async def write_remove(id: int) -> dict[str, int]:
    return {"deleted": await LaneNote.adelete(id=id)}


@http.patch("/lane/write")
async def write_many(data: Rename) -> dict[str, Any]:
    changed = await LaneNote.filter(id__in=[1, 2]).aupdate({"title": data.title})
    return {"changed": sorted(row.id for row in changed)}


@http.post("/lane/write-bulk", status=201)
async def write_bulk(data: Rename) -> dict[str, int]:
    rows = await LaneNote.abulk_create(
        [{"id": 20, "title": data.title}, {"id": 21, "title": data.title}]
    )
    return {"created": len(rows)}


@http.post("/lane/write-bulk-clash", status=201)
async def write_bulk_clash(data: Rename) -> dict[str, int]:
    rows = await LaneNote.abulk_create(
        [{"id": 30, "title": data.title}, {"id": 1, "title": data.title}]
    )
    return {"created": len(rows)}


@http.post("/lane/write-atomic/{id}", status=201, atomic=True)
async def write_atomic(id: int, data: Rename) -> dict[str, int]:
    await LaneNote.acreate(id=id, title=data.title)
    await LaneNote.aget(id=999)
    return {"id": id}


@http.post("/lane/write-atomic-bulk/{id}", status=201, atomic=True)
async def write_atomic_bulk(id: int, data: Rename) -> dict[str, int]:
    rows = await LaneNote.abulk_create(
        [{"id": id, "title": data.title}, {"id": id + 1, "title": data.title}]
    )
    await LaneNote.abulk_create([{"id": id + 2, "title": data.title}])
    await LaneNote.aget(id=999 if id == 50 else 1)
    return {"created": len(rows)}


@http.post("/lane/write-atomic-ok/{id}", status=201, atomic=True)
async def write_atomic_ok(id: int, data: Rename) -> dict[str, int]:
    await LaneNote.acreate(id=id, title=data.title)
    await LaneNote.adelete(id=1)
    return {"id": id}


class LaneResource(API, path="/lane/res"):
    @http.get("/{id}")
    async def one(self, id: int) -> dict[str, Any]:
        found = await LaneNote.aget(id=id)
        return {"id": found.id, "title": found.title}

    @http.get("/boom")
    async def boom(self) -> dict[str, str]:
        raise ValueError("boom")

    @http.post("/make", status=201)
    async def make(self, data: Rename) -> dict[str, int]:
        made = await LaneNote.acreate(id=40, title=data.title)
        return {"id": made.id}


class BuiltResource(API, path="/lane/built"):
    def __init__(self) -> None:
        self.label = "built"

    @http.get("/{id}")
    async def one(self, id: int) -> dict[str, Any]:
        found = await LaneNote.aget(id=id)
        return {"id": found.id, "title": found.title, "label": self.label}


class HeaderedResource(API, path="/lane/headered"):
    response_headers = (("x-lane-owner", "yes"),)

    @http.get("/{id}")
    async def one(self, id: int) -> dict[str, Any]:
        found = await LaneNote.aget(id=id)
        return {"id": found.id, "title": found.title}


HANDLERS: tuple[Callable[..., Any], ...] = (note, notes, count, pure, seen_context)
HANDLERS += (boom, missing, sleeping, plain, piece, pieces)
CLASSES = (LaneResource, BuiltResource, HeaderedResource)
GUARDED = (guarded, slow_auth, limited, limited_sync, search, negotiated)
BODIES = (echo, replace, amend, find, atomic_read, atomic_write, limited_body)
WRITES = (
    write_create,
    write_rename,
    write_remove,
    write_many,
    write_bulk,
    write_bulk_clash,
    write_atomic,
    write_atomic_ok,
    write_atomic_bulk,
)
SERVED = {"/lane/note/{id}", "/lane/notes", "/lane/count", "/lane/pure"}
SERVED |= {"/lane/context", "/lane/boom", "/lane/not-found"}
SERVED |= {"/lane/guarded/{id}", "/lane/slow-auth", "/lane/limited"}
SERVED |= {"/lane/limited-sync", "/lane/search", "/lane/negotiated"}
SERVED |= {"/lane/echo", "/lane/limited-body", "/lane/find"}
SERVED |= {"/lane/atomic/{id}", "/lane/atomic"}
SERVED |= {"/lane/write/{id}", "/lane/write", "/lane/write-bulk"}
SERVED |= {"/lane/write-bulk-clash", "/lane/write-atomic/{id}"}
SERVED |= {"/lane/write-atomic-ok/{id}", "/lane/write-atomic-bulk/{id}"}
SERVED |= {"/lane/res/{id}", "/lane/res/boom", "/lane/res/make"}
SERVED |= {"/lane/piece/{id}", "/lane/pieces"}


def make_app(url: str, **runtime: float) -> Hinoki:
    app = Hinoki(runtime=RuntimeConfig(**runtime))  # type: ignore[arg-type]
    app.include(*HANDLERS, *GUARDED, *BODIES, *WRITES, *CLASSES)
    app.install(DatabaseModule(url), Holder())
    return app


def normalized(received: Received) -> tuple[int, list[tuple[str, str]], bytes]:
    """Without the request id, the one value that differs per request."""
    pattern = re.compile(rb"[0-9a-f]{32}")
    headers = [(k, v) for k, v in received.headers if k not in {"x-request-id", "date"}]
    return received.status, headers, pattern.sub(b"<id>", received.body)


Sent = str | tuple[str, str] | tuple[str, str, str] | tuple[str, str, str, bytes]


def request_of(sent: Sent) -> tuple[str, str, str, bytes]:
    """The method, target, extra headers and body of a request to send."""
    if isinstance(sent, str):
        return "GET", sent, "", b""
    if len(sent) == 2:
        return "GET", sent[0], sent[1], b""
    if len(sent) == 3:
        return sent[0], sent[1], sent[2], b""
    method, target, extra, body = sent
    return method, target, f"{extra}content-length: {len(body)}\r\n", body


async def serve_all(
    url: str,
    targets: Sequence[Sent],
    *,
    native: bool,
    after_start: Callable[[], None] | None = None,
) -> tuple[list[Received], list[int]]:
    worker = KisoWorker(make_app(url), "127.0.0.1", 0, native_dispatch=native)
    port = await worker.start()
    if after_start is not None:
        after_start()
    started: list[int] = []
    if worker.lane is not None:
        begin = worker.lane.start

        def recorded(request: Any) -> bool:
            taken = begin(request)
            started.append(int(taken))
            return taken

        worker.lane.start = recorded  # type: ignore[method-assign]
    try:
        sent = [request_of(target) for target in targets]
        return [
            await fetch(port, method, target, extra, body=body)
            for method, target, extra, body in sent
        ], started
    finally:
        await worker.stop()


TARGETS = [
    "/lane/note/1",
    "/lane/note/3",
    "/lane/note/abc",
    "/lane/notes",
    "/lane/notes?limit=3",
    "/lane/notes?limit=x",
    "/lane/count",
    "/lane/pure",
    "/lane/context",
    "/lane/boom",
    "/lane/not-found",
    "/lane/sleep",
    "/lane/sync",
    "/lane/nowhere",
]


async def test_the_lane_answers_like_the_asyncio_path(url: str) -> None:
    oracle, none = await serve_all(url, TARGETS, native=False)
    served, started = await serve_all(url, TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert served[0].json() == {"id": 1, "title": "one"}
    assert served[9].status == 500
    assert served[10].status == 404
    # note x2, notes x2, count, pure, context, boom, not-found take the lane;
    # the two input errors, the sleeping and the sync handler do not; the
    # unknown path never leaves Rust.
    assert started.count(1) == 9
    assert started.count(0) == 4


JOINED_TARGETS = [
    "/lane/piece/1",
    "/lane/piece/2",
    "/lane/piece/9",
    "/lane/piece/x",
    "/lane/pieces",
    "/lane/pieces?limit=1",
]


async def test_joined_reads_take_the_lane_like_the_asyncio_path(url: str) -> None:
    oracle, none = await serve_all(url, JOINED_TARGETS, native=False)
    served, started = await serve_all(url, JOINED_TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert served[0].json() == {"id": 1, "title": "first", "writer": "ann"}
    assert served[1].json() == {"id": 2, "title": "orphan", "writer": None}
    assert served[2].status == 404
    assert [row["writer"] for row in served[4].json()] == ["ann", None, "ann"]
    # Only the invalid path parameter stays on the asyncio path.
    assert started == [1, 1, 1, 0, 1, 1]


def bearer(token: str) -> str:
    return f"authorization: Bearer {token}\r\n"


GUARDED_TARGETS: list[Sent] = [
    ("/lane/guarded/1", bearer("editor-token")),
    ("/lane/guarded/9", bearer("editor-token")),
    ("/lane/guarded/1", bearer("reader-token")),
    ("/lane/guarded/1", bearer("nobody")),
    ("/lane/guarded/1", ""),
    ("/lane/slow-auth", bearer("editor-token")),
    ("/lane/slow-auth", ""),
    "/lane/limited",
    "/lane/limited-sync",
    "/lane/search",
    "/lane/search?below=2",
    "/lane/search?below=x",
    "/lane/search?other=1",
    "/lane/negotiated",
    ("/lane/negotiated", "accept: text/html\r\n"),
    ("/lane/negotiated", "accept: image/png\r\n"),
]


JSON = "content-type: application/json\r\n"
ATOMIC_TARGETS: list[Sent] = [
    "/lane/atomic/1",
    "/lane/atomic/404",
    ("POST", "/lane/atomic", JSON, b'{"title":"t"}'),
    ("POST", "/lane/atomic", JSON, b'{"title":3}'),
]


async def test_atomic_routes_run_in_a_transaction_in_the_lane(url: str) -> None:
    oracle, none = await serve_all(url, ATOMIC_TARGETS, native=False)
    served, started = await serve_all(url, ATOMIC_TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert [r.status for r in served] == [200, 404, 201, 422]
    assert served[0].json() == {"id": 1, "open": True}
    assert served[2].json() == {"title": "t", "open": True}
    assert started == [1, 1, 1, 1]


async def test_guarded_routes_take_the_lane_like_the_asyncio_path(url: str) -> None:
    oracle, none = await serve_all(url, GUARDED_TARGETS, native=False)
    served, started = await serve_all(url, GUARDED_TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert [r.status for r in served] == [
        200, 404, 403, 401, 401, 200, 401, 429, 429, 200, 200, 422, 422,
        200, 200, 406,
    ]  # fmt: skip
    # Only the unacceptable request stays off the lane: Rust refuses it. The
    # guards judge credentials and query values inside the lane.
    assert started.count(0) == 1
    assert started.count(1) == 15


async def test_a_guard_waiting_on_asyncio_does_not_run_the_handler_twice(
    url: str,
) -> None:
    served, _ = await serve_all(
        url, [("/lane/slow-auth", bearer("editor-token"))] * 5, native=True
    )
    assert [r.json() for r in served] == [{"who": "u-editor"}] * 5


BODY_TARGETS: list[Sent] = [
    ("POST", "/lane/echo", JSON, b'{"title":"a"}'),
    ("POST", "/lane/echo", JSON, b'{"title":"a","rank":4}'),
    ("POST", "/lane/echo", JSON, b'{"title":5}'),
    ("POST", "/lane/echo", JSON, b'{"rank":"x"}'),
    ("POST", "/lane/echo", JSON, b"{nope"),
    ("POST", "/lane/echo", JSON, b""),
    ("POST", "/lane/echo", "content-type: text/plain\r\n", b"hello"),
    ("POST", "/lane/echo", "", b'{"title":"a"}'),
    ("PUT", "/lane/note/2", JSON, b'{"title":"b"}'),
    ("PUT", "/lane/note/404", JSON, b'{"title":"b"}'),
    ("PUT", "/lane/note/2", JSON, b"[]"),
    ("PATCH", "/lane/guarded/2", JSON + bearer("editor-token"), b'{"title":"c"}'),
    ("PATCH", "/lane/guarded/2", JSON + bearer("reader-token"), b'{"title":"c"}'),
    ("PATCH", "/lane/guarded/2", JSON, b'{"title":"c"}'),
    ("PATCH", "/lane/guarded/2", JSON + bearer("editor-token"), b"{nope"),
    ("QUERY", "/lane/find", JSON, b'{"title":"q"}'),
    ("POST", "/lane/limited-body", JSON, b'{"title":"a"}'),
    ("POST", "/lane/limited-body", JSON, b"{nope"),
]


async def test_body_routes_take_the_lane_like_the_asyncio_path(url: str) -> None:
    oracle, none = await serve_all(url, BODY_TARGETS, native=False)
    served, started = await serve_all(url, BODY_TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert [r.status for r in served] == [
        201, 201, 422, 422, 400, 400, 415, 415, 200, 404, 422, 200, 403, 401, 400,
        200, 429, 429,
    ]  # fmt: skip
    assert served[1].json() == {"title": "a", "rank": 4, "total": 3}
    assert started.count(1) == len(BODY_TARGETS)


async def test_a_body_above_the_limit_is_refused_like_the_asyncio_path(
    url: str,
) -> None:
    big: Sent = ("POST", "/lane/echo", JSON, b'{"title":"' + b"x" * 600 + b'"}')
    results = []
    for native in (False, True):
        worker = KisoWorker(
            make_app(url, max_body_bytes=256), "127.0.0.1", 0, native_dispatch=native
        )
        port = await worker.start()
        try:
            method, target, extra, body = request_of(big)
            results.append(await fetch(port, method, target, extra, body=body))
        finally:
            await worker.stop()
    assert results[0].status == results[1].status == 413
    assert normalized(results[0]) == normalized(results[1])


async def test_a_driven_handler_runs_in_its_own_request_context(
    url: str,
) -> None:
    worker = KisoWorker(make_app(url), "127.0.0.1", 0)
    port = await worker.start()
    try:
        first, second = await asyncio.gather(
            fetch(port, "GET", "/lane/context"), fetch(port, "GET", "/lane/context")
        )
    finally:
        await worker.stop()
    ids = {first.json()["request_id"], second.json()["request_id"]}
    assert len(ids) == 2
    assert first.header("x-request-id") == first.json()["request_id"]


WRITE_TARGETS: list[Sent] = [
    ("POST", "/lane/write/10", JSON, b'{"title":"ten"}'),
    ("POST", "/lane/write/10", JSON, b'{"title":"again"}'),
    ("GET", "/lane/note/10", ""),
    ("PUT", "/lane/write/10", JSON, b'{"title":"renamed"}'),
    ("PUT", "/lane/write/99", JSON, b'{"title":"nobody"}'),
    ("GET", "/lane/note/10", ""),
    ("PATCH", "/lane/write", JSON, b'{"title":"both"}'),
    ("DELETE", "/lane/write/10", ""),
    ("DELETE", "/lane/write/10", ""),
    ("GET", "/lane/note/10", ""),
    ("POST", "/lane/write-bulk", JSON, b'{"title":"bulk"}'),
    ("POST", "/lane/write-bulk", JSON, b'{"title":"bulk"}'),
    ("POST", "/lane/write-bulk-clash", JSON, b'{"title":"clash"}'),
    ("GET", "/lane/note/30", ""),
    ("POST", "/lane/write-atomic/40", JSON, b'{"title":"gone"}'),
    ("GET", "/lane/note/40", ""),
    ("POST", "/lane/write-atomic-ok/41", JSON, b'{"title":"kept"}'),
    ("GET", "/lane/note/41", ""),
    ("GET", "/lane/note/1", ""),
    ("GET", "/lane/count", ""),
    ("POST", "/lane/write/11", JSON, b"{nope"),
]


async def test_writes_take_the_lane_like_the_asyncio_path(url: str) -> None:
    oracle, none = await serve_all(url, WRITE_TARGETS, native=False)
    served, started = await serve_all(url, WRITE_TARGETS, native=True)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    statuses = [r.status for r in served]
    assert statuses[:4] == [201, 409, 200, 200]
    assert served[3].json() == {"id": 10, "title": "renamed"}
    assert statuses[4] == 404
    assert statuses[12] == 409
    assert served[13].status == 404
    assert served[15].status == 404
    assert served[17].json() == {"id": 41, "title": "kept"}
    assert served[18].status == 404
    assert started == [1] * len(WRITE_TARGETS)


HOOK_TARGETS: list[Sent] = [
    ("POST", "/lane/write-atomic-bulk/60", JSON, b'{"title":"kept"}'),
    ("GET", "/lane/note/61", ""),
    ("POST", "/lane/write-atomic-bulk/50", JSON, b'{"title":"gone"}'),
    ("GET", "/lane/note/50", ""),
    ("GET", "/lane/note/51", ""),
    ("POST", "/lane/write/70", JSON, b'{"title":"hooked"}'),
    ("PUT", "/lane/write/70", JSON, b'{"title":"hooked again"}'),
    ("GET", "/lane/note/70", ""),
]


async def test_a_hook_added_after_startup_hands_over_without_losing_the_transaction(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The proof saw no hook, so the request starts in the lane; the hook awaits
    asyncio, the request moves to a task in the middle of the transaction, and
    savepoints opened after that must still nest and roll back."""
    calls: list[int] = []

    async def after_save(self: LaneNote) -> None:
        calls.append(self.id)
        await asyncio.sleep(0)

    def hook() -> None:
        monkeypatch.setattr(LaneNote, "after_save", after_save)

    oracle, none = await serve_all(url, HOOK_TARGETS, native=False, after_start=hook)
    monkeypatch.undo()
    oracle_calls, calls[:] = list(calls), []
    served, started = await serve_all(url, HOOK_TARGETS, native=True, after_start=hook)
    assert none == []
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert calls == oracle_calls
    assert [r.status for r in served] == [201, 200, 404, 404, 404, 201, 200, 200]
    assert started == [1] * len(HOOK_TARGETS)


async def test_class_api_handlers_take_the_lane_like_the_asyncio_path(
    url: str,
) -> None:
    targets: list[Sent] = [
        "/lane/res/1",
        "/lane/res/9",
        "/lane/res/x",
        "/lane/res/boom",
        ("POST", "/lane/res/make", JSON, b'{"title":"t"}'),
        ("POST", "/lane/res/make", JSON, b'{"title":3}'),
        "/lane/built/1",
        "/lane/headered/1",
        "/lane/headered/9",
    ]
    oracle, _ = await serve_all(url, targets, native=False)
    served, started = await serve_all(url, targets, native=True)
    assert [normalized(r) for r in served] == [normalized(r) for r in oracle]
    assert served[0].json() == {"id": 1, "title": "one"}
    assert served[6].json()["label"] == "built"
    assert served[7].header("x-lane-owner") == "yes"
    assert served[8].status == 404 and served[8].header("x-lane-owner") == "yes"
    # one, one (not found), boom and both makes take the lane (the invalid body
    # is refused inside it); the invalid path does not, nor does a class that
    # builds itself with application code or one that adds response headers.
    assert started == [1, 1, 0, 1, 1, 1, 0, 0, 0]


def test_only_a_class_with_the_stock_constructor_is_a_native_owner() -> None:
    assert stock_owner(LaneResource)
    assert not stock_owner(BuiltResource)

    class Slotted(API):
        def __new__(cls) -> "Slotted":
            return super().__new__(cls)

    assert not stock_owner(Slotted)


async def test_lane_refusal_names_why_a_route_stays_on_asyncio(
    url: str,
) -> None:
    app = make_app(url)
    reasons = {b.route.path: lane_refusal(b) for b in app.bindings}
    assert {path for path, why in reasons.items() if why is None} == SERVED
    assert reasons["/lane/sync"] == "not an async def handler"
    assert reasons["/lane/sleep"] is not None


async def test_the_switch_keeps_every_handler_on_asyncio(url: str) -> None:
    worker = KisoWorker(make_app(url), "127.0.0.1", 0, native_dispatch=False)
    await worker.start()
    try:
        assert worker.lane is None
    finally:
        await worker.stop()


async def test_routes_report_the_native_lane(url: str) -> None:
    app = make_app(url)
    lanes = {r.path: lanes_of(app)[id(r)] for r in app.routes}
    assert lanes["/lane/note/{id}"] == ("native", "native_dispatch")
    assert lanes["/lane/sleep"][0] == "python"


async def test_resume_continues_a_coroutine_in_a_task() -> None:
    async def work() -> int:
        await asyncio.sleep(0.01)
        return 5

    coro = work()
    yielded = coro.send(None)
    assert await resume(coro, yielded) == 5


async def test_cancelling_a_resumed_coroutine_runs_its_cleanup() -> None:
    cleaned = asyncio.Event()

    async def work() -> None:
        try:
            await asyncio.sleep(10)
        finally:
            cleaned.set()

    coro = work()
    task = asyncio.ensure_future(resume(coro, coro.send(None)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()


class FakeRequest:
    """What a lane needs of a prepared request, recording how it was answered."""

    def __init__(self, request_id: str = "rid", id_ignored: bool = False) -> None:
        self.request_id = request_id
        self.id_ignored = id_ignored
        self.action = 1
        self.native_handler = True
        self.native_error = None
        self.native_args = ()
        self.answers: list[int] = []
        self.refuse_answer = False

    def respond_final(self, status: int, headers: Any, body: bytes) -> None:
        if self.refuse_answer:
            raise OSError("peer gone")
        self.answers.append(status)

    def respond_final_json(
        self, status: int, headers: Any, value: object, strict: bool = False
    ) -> None:
        body = core.encode_json(value, None, False, None)
        self.respond_final(status, headers, body)


class FakePipeline:
    def __init__(self) -> None:
        self.bindings = {1: SimpleNamespace(route=SimpleNamespace(method="GET"))}
        self.app = SimpleNamespace(runtime=SimpleNamespace(request_timeout=None))
        self.failure: Response | Exception | None = None
        self.gate: asyncio.Event | None = None

    def native_context(self, _rid: str) -> contextvars.Context:
        return contextvars.copy_context()

    def drive_native(self, *_args: Any) -> None:
        return None

    def native_failure_now(self, _error: Exception, _rid: str) -> Response | None:
        if isinstance(self.failure, Exception):
            raise self.failure
        return self.failure

    async def native_failure(self, _error: Exception, _rid: str) -> Response:
        if isinstance(self.failure, Exception):
            raise self.failure
        return Response(500)

    async def native_continue(self, *_args: Any) -> Response:
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.failure, Exception):
            raise self.failure
        return Response(204)


def make_lane() -> tuple[NativeLane, FakePipeline, list[FakeRequest]]:
    failed: list[FakeRequest] = []
    pipeline = FakePipeline()
    lane = NativeLane(
        cast("Any", pipeline),
        frozenset(),
        set(),
        cast("Any", failed.append),
        lambda _r: cast("Any", None),
    )
    lane.actions = frozenset({1})
    return lane, pipeline, failed


def run_of(lane: NativeLane, request: FakeRequest) -> Run:
    run = Run(
        cast("Any", request), cast("Any", SimpleNamespace()), contextvars.copy_context()
    )
    lane.runs.add(run)
    return run


def test_a_timeout_answers_504() -> None:
    assert timeout_response().status == 504


async def test_a_handler_that_returns_no_response_fails_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lane, _pipeline, failed = make_lane()
    request = FakeRequest()
    run = run_of(lane, request)
    lane._finish(run, "not a response", None, None)
    assert failed == [request] and not lane.runs
    assert "returned no response" in caplog.text


@pytest.mark.parametrize("ending", [SystemExit(3), asyncio.CancelledError()])
async def test_a_handler_ending_with_a_base_exception_is_an_error(
    ending: BaseException,
) -> None:
    lane, pipeline, failed = make_lane()
    pipeline.failure = Response(500)
    request, direct = FakeRequest(), FakeRequest()
    lane._finish(run_of(lane, request), None, ending, None)
    lane._finish_direct(run_of(lane, direct), None, ending, None)
    assert request.answers == direct.answers == [500] and failed == []


async def test_a_keyboard_interrupt_fails_the_request_and_reaches_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lane, _pipeline, failed = make_lane()
    raised: list[object] = []
    loop = SimpleNamespace(
        call_soon_threadsafe=lambda _call, error: raised.append(error)
    )
    monkeypatch.setattr(lane, "loop", loop)
    request, stop = FakeRequest(), KeyboardInterrupt()
    lane._finish(run_of(lane, request), None, stop, None)
    assert failed == [request] and raised == [stop]


async def test_a_deadline_answers_504_and_a_shutdown_cancel_answers_nothing() -> None:
    lane, _pipeline, failed = make_lane()
    late, cancelled = FakeRequest(), FakeRequest()
    lane._finish(run_of(lane, late), None, asyncio.CancelledError(), "deadline")
    lane._finish(run_of(lane, cancelled), None, asyncio.CancelledError(), "cancelled")
    assert late.answers == [504]
    assert cancelled.answers == [] and failed == []


async def test_an_error_is_answered_in_place_or_translated_in_a_task() -> None:
    lane, pipeline, failed = make_lane()
    now, later = FakeRequest(), FakeRequest()
    pipeline.failure = Response(418)
    lane._finish(run_of(lane, now), None, ValueError("x"), None)
    assert now.answers == [418]
    pipeline.failure = None
    lane._finish(run_of(lane, later), None, ValueError("x"), None)
    await asyncio.gather(*lane.tasks)
    assert later.answers == [500] and failed == []


async def test_an_error_translation_that_itself_fails_fails_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lane, pipeline, failed = make_lane()
    in_place, in_task = FakeRequest(), FakeRequest()
    pipeline.failure = RuntimeError("translator broke")
    lane._finish(run_of(lane, in_place), None, ValueError("x"), None)
    assert failed == [in_place] and "could not be translated" in caplog.text
    pipeline.failure = RuntimeError("translator broke")
    task = asyncio.ensure_future(
        lane._translate(run_of(lane, in_task), ValueError("x"))
    )
    await task
    assert failed == [in_place, in_task]


async def test_an_answer_the_peer_cannot_take_fails_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    lane, _pipeline, failed = make_lane()
    request = FakeRequest()
    request.refuse_answer = True
    lane._respond(run_of(lane, request), Response(200))
    assert failed == [request] and "could not be answered" in caplog.text


async def test_a_completion_from_another_thread_is_finished_on_the_loop() -> None:
    lane, _pipeline, _failed = make_lane()
    request = FakeRequest()
    run = run_of(lane, request)
    seen: list[Any] = []
    lane._finish = lambda *args: seen.append(args)  # type: ignore[method-assign]
    await asyncio.to_thread(lane._done, run, Response(200), None, None)
    await asyncio.sleep(0)
    assert len(seen) == 1 and seen[0][0] is run


async def test_a_handover_from_another_thread_continues_on_the_loop() -> None:
    lane, pipeline, failed = make_lane()
    pipeline.gate = asyncio.Event()
    request = FakeRequest()
    run = run_of(lane, request)

    async def parked() -> None:
        return None

    coro = parked()
    handover = (coro, contextvars.copy_context(), None, 1.0, "cancelled")
    await asyncio.to_thread(lane._foreign, run, *handover)
    await asyncio.sleep(0)
    assert len(lane.unwinding) == 1 and run not in lane.runs
    pipeline.gate.set()
    await asyncio.gather(*lane.tasks)
    assert request.answers == [204] and not lane.unwinding and failed == []
    coro.close()


@pytest.mark.parametrize(
    ("reason", "answers"), [("deadline", [504]), ("cancelled", [])]
)
async def test_a_cancelled_drive_that_cleans_up_on_asyncio_keeps_its_reason(
    reason: str, answers: list[int]
) -> None:
    """The driver threw the ``CancelledError``, so the task that finishes the
    cleanup was never cancelled itself: it is still no failure of the handler."""
    lane, pipeline, failed = make_lane()
    cast("Any", pipeline).native_continue = Pipeline(Hinoki()).native_continue
    request = FakeRequest()

    async def handler() -> None:
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            await asyncio.sleep(0)

    coro = handler()
    coro.send(None)
    yielded = coro.throw(asyncio.CancelledError())
    run = run_of(lane, request)
    lane._foreign(run, coro, contextvars.copy_context(), yielded, None, reason)
    await asyncio.gather(*lane.tasks, return_exceptions=True)
    assert request.answers == answers and failed == []


async def test_a_handover_whose_continuation_fails_fails_the_request() -> None:
    lane, pipeline, failed = make_lane()
    request = FakeRequest()
    pipeline.failure = RuntimeError("broken")
    await lane._answer(run_of(lane, request), pipeline.native_continue())
    assert failed == [request]


async def test_shutdown_cancels_every_driven_handler_and_waits_for_them() -> None:
    lane, _pipeline, _failed = make_lane()
    cancelled: list[str] = []
    started = run_of(lane, FakeRequest("a"))
    started.handle = cast("Any", SimpleNamespace(cancel=lambda: cancelled.append("a")))
    run_of(lane, FakeRequest("b"))
    lane.cancel_all()
    assert cancelled == ["a"]

    async def unwind() -> None:
        await asyncio.sleep(0.01)
        lane.runs.clear()

    unwinder = asyncio.ensure_future(unwind())
    await asyncio.wait_for(lane.drain(), timeout=5)
    await unwinder


async def test_a_request_with_an_ignored_id_is_logged_and_a_failed_start_unregisters(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lane, _pipeline, _failed = make_lane()

    def refuse(*_args: Any) -> None:
        raise RuntimeError("no handle")

    monkeypatch.setattr(core, "run_native", refuse)
    with pytest.raises(RuntimeError, match="no handle"):
        lane.start(cast("Any", FakeRequest(id_ignored=True)))
    assert not lane.runs and "ignored invalid request ID" in caplog.text


def test_closing_a_resumed_coroutine_closes_the_coroutine() -> None:
    closed: list[bool] = []
    coro = SimpleNamespace(close=lambda: closed.append(True))
    generator = resume(coro, "yielded")
    assert next(generator) == "yielded"
    generator.close()
    assert closed == [True]


async def test_deferred_json_sends_headers_and_translates_encode_errors() -> None:
    lane, pipeline, failed = make_lane()
    sent: list[tuple[int, list[tuple[bytes, bytes]], bytes]] = []

    class RecordingRequest(FakeRequest):
        def respond_final(self, status: int, headers: Any, body: bytes) -> None:
            sent.append((status, list(headers), body))
            super().respond_final(status, headers, body)

    ok_req = RecordingRequest("ok")
    ok_run = run_of(lane, ok_req)
    ok_run.ctx.run(context.rate_limit_headers.set, (("x-ratelimit-remaining", "9"),))
    lane._finish(
        ok_run,
        Response(200, b"", [(b"content-type", b"application/json")], payload={"a": 1}),
        None,
        None,
    )
    assert sent == [
        (
            200,
            [
                (b"content-type", b"application/json"),
                (b"x-ratelimit-remaining", b"9"),
            ],
            b'{"a":1}',
        )
    ]

    bad_finish = FakeRequest("bad-finish")
    pipeline.failure = Response(500)
    lane._finish(
        run_of(lane, bad_finish),
        Response(200, b"", [(b"content-type", b"application/json")], payload=object()),
        None,
        None,
    )
    assert bad_finish.answers == [500] and failed == []

    bad_handover = FakeRequest("bad-handover")
    handover_run = run_of(lane, bad_handover)

    async def deferred_bad() -> Response:
        return Response(
            200, b"", [(b"content-type", b"application/json")], payload=object()
        )

    task = lane._track(lane._answer(handover_run, deferred_bad()), handover_run.ctx)
    await task
    assert bad_handover.answers == [500] and failed == []


async def test_handle_native_is_non_deferred_and_atomic_rolls_back_on_encode_error(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite://{tmp_path / 'atomic_encode.sqlite3'}"

    @http.get("/plain")
    async def plain() -> dict[str, int]:
        return {"n": 1}

    @http.post("/atomic-bad", atomic=True, validate_response=False)
    async def atomic_bad() -> dict[str, object]:
        await LaneNote.acreate(id=99, title="rolled-back")
        return {"bad": object()}

    app = Hinoki(
        include=[plain, atomic_bad],
        modules=[DatabaseModule(db_url), Holder()],
    )
    Holder.current.clear()
    pipeline = app.asgi().pipeline
    await pipeline.lifespan.startup()
    try:
        plain_binding = next(b for b in pipeline.bindings if b.route.path == "/plain")
        atomic_binding = next(
            b for b in pipeline.bindings if b.route.path == "/atomic-bad"
        )
        eager = await pipeline.handle_native(plain_binding, "r1", {}, None)
        assert eager.payload is NO_PAYLOAD and eager.body == b'{"n":1}'

        ctx = pipeline.native_context("r2")
        deferred = await asyncio.get_running_loop().create_task(
            pipeline.drive_native(plain_binding, {}), context=ctx
        )
        assert deferred.payload == {"n": 1} and deferred.body == b""

        with pytest.raises(TypeError, match="not JSON serializable"):
            await asyncio.get_running_loop().create_task(
                pipeline.drive_native(atomic_binding, {}),
                context=pipeline.native_context("r3"),
            )
        db = Holder.current[-1]
        rows = await db.afetch("select id from lane_notes where id = 99")
        assert rows == []
    finally:
        await pipeline.lifespan.shutdown()


_ISOLATION_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "direct_isolation_var", default="clean"
)
_PURE_DATA: dict[str, object] = {"ok": True}


def test_is_context_free_distinguishes_pure_and_stateful_handlers() -> None:
    async def pure_literal() -> dict[str, object]:
        return {"ok": True}

    async def pure_module_attr() -> int:
        return os.SEEK_SET

    async def reads_request_id() -> dict[str, str | None]:
        return {"rid": request_id.get()}

    async def writes_context_var() -> dict[str, str]:
        _ISOLATION_VAR.set("dirty")
        return {"v": "dirty"}

    async def awaits_work() -> None:
        await asyncio.sleep(0)

    assert is_context_free(pure_literal)
    assert is_context_free(pure_module_attr)
    assert not is_context_free(reads_request_id)
    assert not is_context_free(writes_context_var)
    assert not is_context_free(awaits_work)


async def test_direct_dispatch_preserves_contextvar_isolation_and_request_id() -> None:
    @http.get("/pure")
    async def pure() -> dict[str, object]:
        return _PURE_DATA

    @http.get("/rid")
    async def get_rid() -> dict[str, str | None]:
        return {"rid": request_id.get()}

    @http.get("/leak")
    async def check_leak() -> dict[str, str]:
        before = _ISOLATION_VAR.get()
        _ISOLATION_VAR.set("dirty")
        return {"before": before}

    @http.get("/boom")
    async def boom() -> dict[str, object]:
        return _PURE_DATA["missing"]  # type: ignore[return-value]

    app = Hinoki(include=[pure, get_rid, check_leak, boom])
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        assert worker._direct_dispatch is not None
        pure_resp = await fetch(port, "GET", "/pure")
        assert pure_resp.status == 200 and pure_resp.body == b'{"ok":true}'

        rid1 = await fetch(port, "GET", "/rid")
        rid2 = await fetch(port, "GET", "/rid")
        body1 = core.decode_json(rid1.body)
        body2 = core.decode_json(rid2.body)
        assert rid1.status == 200 and rid2.status == 200
        assert body1["rid"] and body2["rid"] and body1["rid"] != body2["rid"]
        assert body1["rid"] == dict(rid1.headers)["x-request-id"]
        assert body2["rid"] == dict(rid2.headers)["x-request-id"]

        leak1 = await fetch(port, "GET", "/leak")
        leak2 = await fetch(port, "GET", "/leak")
        assert core.decode_json(leak1.body) == {"before": "clean"}
        assert core.decode_json(leak2.body) == {"before": "clean"}

        boom_resp = await fetch(port, "GET", "/boom")
        assert boom_resp.status == 500 and dict(boom_resp.headers).get("x-request-id")
    finally:
        await worker.stop()


@pytest.mark.parametrize(("limited", "client"), [(True, ("1.2.3.4", 9)), (False, None)])
def test_native_body_carries_the_peer_only_for_a_rate_limit(
    limited: bool, client: tuple[str, int] | None
) -> None:
    route = SimpleNamespace(
        rate_limit=object() if limited else None, renderers=[], access=None
    )
    binding = SimpleNamespace(route=route, body_param=None, query_param=None)
    request = SimpleNamespace(
        native_principal=None,
        headers=[(b"x", b"y")],
        query=b"",
        client=("1.2.3.4", 9),
        header_dict={},
    )
    body = build_native_body(cast(Any, None), cast(Any, binding), cast(Any, request))
    assert body.client == client


async def test_kiso_fallback_lane_uses_deferred_json_and_preserves_parity(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite://{tmp_path / 'deferred_fallback.sqlite3'}"

    @http.get("/plain")
    async def plain() -> dict[str, int]:
        return {"n": 1}

    @http.get("/rows")
    async def rows() -> list[dict[str, object]]:
        return [{"id": 1, "name": "a"}]

    @http.get("/rows-miss")
    async def rows_miss() -> list[dict[str, object]]:
        return [{"id": 1, "bad": float("nan")}]

    @http.get("/bad-json", validate_response=False)
    async def bad_json() -> dict[str, object]:
        return {"bad": object()}

    @http.get("/empty")
    async def empty() -> None:
        return None

    @http.post("/atomic-bad", atomic=True, validate_response=False)
    async def atomic_bad() -> dict[str, object]:
        await LaneNote.acreate(id=77, title="rolled-back")
        return {"bad": object()}

    app = Hinoki(
        include=[plain, rows, rows_miss, bad_json, empty, atomic_bad],
        modules=[DatabaseModule(db_url), Holder()],
    )
    Holder.current.clear()
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=False)
    worker.core.set_ready(True)
    await worker.pipeline.lifespan.startup()
    try:
        plain_binding = next(
            b for b in worker.pipeline.bindings if b.route.path == "/plain"
        )
        atomic_binding = next(
            b for b in worker.pipeline.bindings if b.route.path == "/atomic-bad"
        )
        deferred = await worker.pipeline.handle_native(
            plain_binding, "r" * 32, {}, None, None, True
        )
        assert deferred.payload == {"n": 1} and deferred.body == b""

        atomic_resp = await worker.pipeline.handle_native(
            atomic_binding, "r" * 32, {}, None, None, True
        )
        assert atomic_resp.status == 500 and atomic_resp.payload is NO_PAYLOAD
        db = Holder.current[-1]
        assert await db.afetch("select id from lane_notes where id = 77") == []

        for path, expected_status, expected_body in [
            ("/plain", 200, b'{"n":1}'),
            ("/rows", 200, b'[{"id":1,"name":"a"}]'),
            ("/empty", 204, b""),
        ]:
            submission = worker.core.submit("GET", path, b"", [])
            [request] = worker.core.drain(1)
            await worker._serve(request)
            reply = submission.reply()
            assert reply is not None
            assert reply[0] == expected_status
            assert reply[2] == expected_body

        for path in ("/rows-miss", "/bad-json"):
            submission = worker.core.submit("GET", path, b"", [])
            [request] = worker.core.drain(1)
            await worker._serve(request)
            reply = submission.reply()
            assert reply is not None
            assert reply[0] == 500
    finally:
        await worker.pipeline.lifespan.shutdown()


def test_handoff_batch_returns_value_and_propagates_errors() -> None:
    assert core.handoff_batch(lambda: 123) == 123

    def explode() -> None:
        raise RuntimeError("batch boom")

    with pytest.raises(RuntimeError, match="batch boom"):
        core.handoff_batch(explode)


async def test_native_lane_avoids_eager_body_header_dict_and_empty_query_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parse_calls: list[bytes] = []
    real_parse = core.parse_query_string

    def counting_parse(raw: bytes, limit: int) -> dict[str, list[str]]:
        parse_calls.append(raw)
        return real_parse(raw, limit)

    monkeypatch.setattr(core, "parse_query_string", counting_parse)

    @http.get("/lane/lazy-auth", access=Access(TokenAuth()))
    async def lazy_auth(who: Caller[str]) -> dict[str, str]:
        return {"id": who.id}

    app = Hinoki(include=[lazy_auth])
    pipeline = app.asgi().pipeline
    binding = pipeline.bindings[0]
    source_calls = 0
    header_dict_calls = 0
    rid_reads = 0

    class CountingRequest:
        action = 0
        native_handler = True
        native_error = None
        id_ignored = False
        native_args: ClassVar[dict[str, object]] = {}
        native_principal = None
        query = b""
        headers: ClassVar[list[tuple[bytes, bytes]]] = []
        client = None

        @property
        def request_id(self) -> str:
            nonlocal rid_reads
            rid_reads += 1
            return "rid-1"

        @property
        def header_dict(self) -> dict[str, str]:
            nonlocal header_dict_calls
            header_dict_calls += 1
            return {"authorization": "Bearer reader-token"}

        def header(self, name: str) -> str | None:
            return "Bearer reader-token" if name == "authorization" else None

    def make_source(_req: Any) -> Any:
        nonlocal source_calls
        source_calls += 1
        return SimpleNamespace()

    lane = NativeLane(pipeline, frozenset({0}), set(), lambda _req: None, make_source)
    req = CountingRequest()
    native_body = lane._request_data(cast("Any", req), 0, binding)
    assert native_body is not None
    assert native_body.source is None
    assert native_body.header_dict is None
    assert native_body.header_request is cast("Any", req)
    assert source_calls == 0
    assert header_dict_calls == 0

    response = await pipeline.drive_native(binding, {}, native_body)
    assert response.status == 200
    assert response.payload == {"id": "u-reader"}
    assert parse_calls == []
    assert header_dict_calls == 0

    captured_coros: list[Any] = []

    def fake_run_native(coro: Any, *_args: Any) -> Any:
        captured_coros.append(coro)
        return SimpleNamespace(cancel=lambda: None)

    monkeypatch.setattr(core, "run_native", fake_run_native)
    assert lane.start(cast("Any", req)) is True
    assert rid_reads == 1
    assert source_calls == 0
    for coro in captured_coros:
        coro.close()


class TimedTokens(TokenAuth):
    """Bounds its lookup with ``asyncio.timeout``, which needs the current
    task, and records what the provider sees of the request."""

    seen: ClassVar[list[tuple[bool, str | None]]] = []

    async def resolve_token(self, token: str) -> Caller[str] | None:
        async with asyncio.timeout(1):
            await asyncio.sleep(0)
        TimedTokens.seen.append((asyncio.current_task() is not None, request_id.get()))
        return await super().resolve_token(token)


class WaitingTokens(TokenAuth):
    """Bounds its lookup with ``asyncio.wait_for`` and awaits nothing else."""

    async def resolve_token(self, token: str) -> Caller[str] | None:
        return await asyncio.wait_for(super().resolve_token(token), 1)


@http.get("/timed/{id}", access=Access(auth=TimedTokens()))
async def timed(id: int, who: Caller[str]) -> dict[str, Any]:
    return {"id": id, "who": who.id}


@http.post("/timed", status=201, access=Access(auth=TimedTokens()))
async def timed_body(data: NewNote, who: Caller[str]) -> dict[str, Any]:
    return {"title": data.title, "who": who.id}


@http.get("/waiting", access=Access(auth=WaitingTokens()))
async def waiting(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


class SlowTimedTokens(TokenAuth):
    """Outlasts any short request timeout inside its own longer one."""

    async def resolve_token(self, token: str) -> Caller[str] | None:
        async with asyncio.timeout(5):
            await asyncio.sleep(1)
        return await super().resolve_token(token)


class SyncTokens(BearerAuth[str]):
    """A plain ``def`` lookup, which runs on the executor."""

    def resolve_token(self, token: str) -> Caller[str] | None:
        return TOKENS.get(token)


class TimedLimit:
    """A rate limit policy that bounds its own check."""

    async def check(self, context: RateLimitContext) -> None:
        async with asyncio.timeout(1):
            await asyncio.sleep(0)
        raise TooManyRequests(5)


class ModelTokens(JWTAuth[str]):
    """Loads the caller with a native read only: provable."""

    keys: ClassVar[list[JWTKey]] = [JWTKey("k", "HS256", b"s" * 32)]

    async def resolve_claims(self, claims: dict[str, Any]) -> Caller[str] | None:
        found = await LaneNote.aget_or_none(id=claims["sub"])
        return None if found is None else Caller(str(found.id), found.title)


@http.get("/timed-any", access=Access(auth=[TimedTokens(), SyncTokens()]))
async def timed_any(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/timed-limit", rate_limit=TimedLimit())
async def timed_limit() -> dict[str, str]:
    return {"ran": "yes"}


@http.get("/sync-auth", access=Access(auth=SyncTokens()))
async def sync_auth(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/slow-timed", access=Access(auth=SlowTimedTokens()))
async def slow_timed(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/model-auth", access=Access(auth=ModelTokens()))
async def model_auth(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


async def serve_lane(
    app: Hinoki, sent: Sequence[Sent]
) -> tuple[list[Received], list[bool], set[str]]:
    """Serve ``sent`` through the lane and tell, per request, whether the lane
    took it, and which routes it starts in a task."""
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    lane = worker.lane
    assert lane is not None
    begin = lane.start
    started: list[bool] = []

    def recorded(request: Any) -> bool:
        started.append(begin(request))
        return started[-1]

    lane.start = recorded  # type: ignore[method-assign]
    in_task = {lane.pipeline.bindings[a].route.path for a in lane.in_task}
    try:
        served = [
            await fetch(port, method, target, extra, body=body)
            for method, target, extra, body in map(request_of, sent)
        ]
    finally:
        await worker.stop()
    return served, started, in_task


async def test_a_provider_using_asyncio_timeouts_is_served_in_a_task() -> None:
    TimedTokens.seen.clear()
    app = Hinoki(include=[timed, timed_body, waiting])
    sent: list[Sent] = [
        ("/timed/7", bearer("editor-token")),
        ("/timed/7", bearer("nobody")),
        ("POST", "/timed", JSON + bearer("editor-token"), b'{"title":"t"}'),
        ("/waiting", bearer("reader-token")),
    ]
    served, started, in_task = await serve_lane(app, sent)
    assert in_task == {"/timed/{id}", "/timed", "/waiting"}
    assert [r.status for r in served] == [200, 401, 201, 200]
    assert served[0].json() == {"id": 7, "who": "u-editor"}
    assert served[2].json() == {"title": "t", "who": "u-editor"}
    assert served[3].json() == {"who": "u-reader"}
    assert started == [True] * 4
    ids = [served[i].header("x-request-id") for i in (0, 1, 2)]
    assert TimedTokens.seen == [(True, rid) for rid in ids]


async def test_composed_providers_and_policies_using_timeouts_start_in_a_task() -> None:
    TimedTokens.seen.clear()
    app = Hinoki(include=[timed_any, timed_limit, sync_auth])
    sent: list[Sent] = [
        ("/timed-any", bearer("editor-token")),
        ("/timed-any", bearer("nobody")),
        "/timed-limit",
        ("/sync-auth", bearer("reader-token")),
        ("/sync-auth", bearer("nobody")),
    ]
    served, started, in_task = await serve_lane(app, sent)
    # The sync provider is not judged: it keeps the task-less path.
    assert in_task == {"/timed-any", "/timed-limit"}
    assert [r.status for r in served] == [200, 401, 429, 200, 401]
    assert served[0].json() == {"who": "u-editor"}
    assert served[3].json() == {"who": "u-reader"}
    assert started == [True] * 5
    # The timed member judged both tokens, in a task.
    assert [seen for seen, _ in TimedTokens.seen] == [True, True]


async def test_a_provider_in_a_task_is_bounded_by_the_request_timeout() -> None:
    app = Hinoki(include=[slow_timed], runtime=RuntimeConfig(request_timeout=0.05))
    served, started, in_task = await serve_lane(
        app, [("/slow-timed", bearer("editor-token"))]
    )
    assert in_task == {"/slow-timed"}
    assert started == [True]
    assert served[0].status == 504


def test_only_guards_with_unprovable_application_code_need_a_task() -> None:
    app = Hinoki(
        include=[guarded, slow_auth, limited, limited_sync, timed, sync_auth],
        runtime=RuntimeConfig(),
    )
    app.include(model_auth, timed_any, timed_limit)
    refusals = {
        b.route.path: guard_task_refusal(b) for b in app.asgi().pipeline.bindings
    }
    # Provable or Hinoki's own code: driven without a task.
    for path in ("/lane/guarded/{id}", "/lane/limited", "/lane/limited-sync"):
        assert refusals[path] is None, path
    assert refusals["/sync-auth"] is None
    assert refusals["/model-auth"] is None
    assert refusals["/timed/{id}"] == "TimedTokens.resolve_token: it uses AsyncWith"
    assert refusals["/lane/slow-auth"] == (
        "SlowTokens.resolve_token: an await is not on a Model class"
    )
    assert refusals["/timed-any"] is not None
    assert refusals["/timed-limit"] == "TimedLimit.check: it uses AsyncWith"


def test_a_method_set_on_a_provider_instance_needs_a_task() -> None:
    tokens = TokenAuth()

    async def resolve_token(token: str) -> Caller[str] | None:
        async with asyncio.timeout(1):
            return None

    async def provable(token: str) -> Caller[str] | None:
        return None

    tokens.resolve_token = resolve_token  # type: ignore[method-assign]

    @http.get("/patched", access=Access(auth=tokens))
    async def patched(who: Caller[str]) -> dict[str, str]:
        return {"who": who.id}

    binding = Hinoki(include=[patched]).asgi().pipeline.bindings[0]
    assert guard_task_refusal(binding) == (
        "resolve_token is set on the instance: it uses AsyncWith"
    )
    # An instance-held hook that passes the proof keeps the task-less path.
    tokens.resolve_token = provable  # type: ignore[method-assign]
    assert guard_task_refusal(binding) is None


class SyncKeys(APIKeyAuth[str]):
    def resolve(self, value: str) -> Caller[str] | None:
        return TOKENS.get(value)


class SourcedTokens(JWTAuth[str]):
    jwks = JWKSSource(
        "https://fake.local/jwks", client=HTTPClient.fake(), algorithms=["EdDSA"]
    )

    async def resolve_claims(self, claims: dict[str, Any]) -> Caller[str] | None:
        return Caller(claims["sub"], "user")


def by_header(context: RateLimitContext) -> str:
    return "fixed"


def test_stock_limits_and_plain_providers_keep_the_task_less_path() -> None:
    limits = [
        RateLimit(10, 60),
        RateLimit(10, 60, key="caller"),
        RateLimit(10, 60, key=by_header),
        RateLimit(10, 60, storage=MemoryLimits()),
    ]
    routes = []
    for number, limit in enumerate(limits):

        @http.get(f"/stock/{number}", rate_limit=limit)
        async def stock() -> dict[str, str]:
            return {}

        routes.append(stock)

    @http.get("/keys", access=Access(auth=SyncKeys()))
    async def keyed(who: Caller[str]) -> dict[str, str]:
        return {"who": who.id}

    @http.get("/sourced", access=Access(auth=SourcedTokens()))
    async def sourced(who: Caller[str]) -> dict[str, str]:
        return {"who": who.id}

    bindings = Hinoki(include=[*routes, keyed, sourced]).asgi().pipeline.bindings
    assert {b.route.path: guard_task_refusal(b) for b in bindings} == {
        "/stock/0": None,
        "/stock/1": None,
        "/stock/2": None,
        "/stock/3": None,
        "/keys": None,
        "/sourced": None,
    }


def with_timeout(method: Callable[..., Any]) -> Callable[..., Any]:
    """An application wrapper around a Hinoki method: ``wraps`` copies the
    method's module, but the wrapper is application code."""

    @functools.wraps(method)
    async def bounded(self: object, value: str) -> object:
        async with asyncio.timeout(1):
            return await method(self, value)

    return bounded


def waiting_for(method: Callable[..., Any]) -> Callable[..., Any]:
    """A plain ``def`` wrapper returning a coroutine: it runs on the executor,
    and the wait for the executor already moves the request to a task."""

    @functools.wraps(method)
    def bounded(self: object, value: str) -> object:
        return asyncio.wait_for(method(self, value), 1)

    return bounded


class WrappedTokens(TokenAuth):
    resolve = with_timeout(BearerAuth.resolve)


class WaitedTokens(TokenAuth):
    resolve = waiting_for(BearerAuth.resolve)


@http.get("/wrapped", access=Access(auth=WrappedTokens()))
async def wrapped(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/waited", access=Access(auth=WaitedTokens()))
async def waited(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


async def timed_check(context: RateLimitContext) -> None:
    async with asyncio.timeout(1):
        await asyncio.sleep(0)
    raise TooManyRequests(5)


class InstanceLimit:
    """A policy whose ``check`` is held by the instance, not its class."""

    def __init__(self) -> None:
        self.check = timed_check


@http.get("/instance-limit", rate_limit=InstanceLimit())
async def instance_limit() -> dict[str, str]:
    return {"ran": "yes"}


@http.get("/namespace-limit", rate_limit=SimpleNamespace(check=timed_check))
async def namespace_limit() -> dict[str, str]:
    return {"ran": "yes"}


async def test_async_wrappers_of_hinoki_methods_start_in_a_task() -> None:
    app = Hinoki(include=[wrapped, waited])
    sent: list[Sent] = [
        ("/wrapped", bearer("editor-token")),
        ("/wrapped", bearer("nobody")),
        ("/waited", bearer("reader-token")),
    ]
    served, started, in_task = await serve_lane(app, sent)
    assert in_task == {"/wrapped"}
    assert [r.status for r in served] == [200, 401, 200]
    assert served[0].json() == {"who": "u-editor"}
    assert served[2].json() == {"who": "u-reader"}
    assert started == [True] * 3


async def test_a_policy_holding_its_check_on_the_instance_starts_in_a_task() -> None:
    app = Hinoki(include=[instance_limit, namespace_limit])
    served, started, in_task = await serve_lane(
        app, ["/instance-limit", "/namespace-limit"]
    )
    assert in_task == {"/instance-limit", "/namespace-limit"}
    assert [r.status for r in served] == [429, 429]
    assert started == [True, True]


class RevokingTokens(ModelTokens):
    """Adds a method Hinoki never calls: it is not judged."""

    async def revoke(self, token: str) -> None:
        async with asyncio.timeout(1):
            await asyncio.sleep(0)


async def resolve_session(data: Any) -> Caller[str] | None:
    found = await LaneNote.aget_or_none(id=data["note"])
    return None if found is None else Caller(str(found.id), found.title)


def sync_session(data: Any) -> Caller[str] | None:
    return TOKENS.get(data["token"])


async def timed_session(data: Any) -> Caller[str] | None:
    async with asyncio.timeout(1):
        return TOKENS.get(data["token"])


class SlotLimit:
    __slots__ = ("check",)

    def __init__(self) -> None:
        self.check = timed_check


def test_only_the_hooks_hinoki_calls_are_judged() -> None:
    assert own_code_refusal(SlotLimit()) == (
        "check is set on the instance: it uses AsyncWith"
    )
    assert provider_refusal(RevokingTokens(), None) is None
    assert provider_refusal(SessionAuth(resolve_session), None) is None
    assert provider_refusal(SessionAuth(sync_session), None) is None
    assert provider_refusal(SessionAuth(timed_session), None) == (
        "resolve is set on the instance: it uses AsyncWith"
    )
    assert provider_refusal(WrappedTokens(), None) == (
        "WrappedTokens.resolve: wrapped by another decorator"
    )
    assert provider_refusal(WaitedTokens(), None) is None


class CookieWaitedTokens(JWTAuth[str]):
    """A cookie token is resolved by awaiting ``resolve_token`` directly, so
    the coroutine the plain ``def`` wrapper returns gets no executor wait."""

    keys: ClassVar[list[JWTKey]] = [JWTKey("k", "HS256", b"s" * 32)]
    cookie: ClassVar[str | None] = "token"
    resolve_token = waiting_for(JWTAuth.resolve_token)

    async def resolve_claims(self, claims: dict[str, Any]) -> Caller[str] | None:
        return Caller(claims["sub"], "user")


class WaitedLimit(RateLimit):
    """``adecide`` is awaited directly, whatever it is."""

    def adecide(self, context: RateLimitContext) -> Any:
        return asyncio.wait_for(RateLimit.adecide(self, context), 1)


COOKIE_TOKENS = CookieWaitedTokens()


@http.get("/cookie-waited", access=Access(auth=COOKIE_TOKENS))
async def cookie_waited(who: Caller[str]) -> dict[str, str]:
    return {"who": who.id}


@http.get("/waited-limit", rate_limit=WaitedLimit(10, 60, storage=MemoryLimits()))
async def waited_limit() -> dict[str, str]:
    return {"ran": "yes"}


async def test_plain_def_hooks_hinoki_awaits_directly_start_in_a_task() -> None:
    token = COOKIE_TOKENS.issue({"sub": "u-cookie"})
    app = Hinoki(include=[cookie_waited, waited_limit])
    served, started, in_task = await serve_lane(
        app, [("/cookie-waited", f"cookie: token={token}\r\n"), "/waited-limit"]
    )
    assert in_task == {"/cookie-waited", "/waited-limit"}
    assert [r.status for r in served] == [200, 200]
    assert served[0].json() == {"who": "u-cookie"}
    assert started == [True, True]
    assert own_code_refusal(COOKIE_TOKENS) == (
        "CookieWaitedTokens.resolve_token: not a plain async function"
    )
