"""Handlers that end with something other than an ``Exception``, one route per
way Hinoki runs a handler. ``kind`` picks how it ends (see ``ENDINGS``)."""

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, ClassVar

from hinoki import Access, Caller, Hinoki, Schema, http
from hinoki.auth import BearerAuth
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ErrorEvent
from hinoki.http import (
    Event,
    EventStream,
    Middleware,
    MiddlewareRequest,
    Next,
    Stream,
)
from hinoki.http.request import Request
from hinoki.idempotency import Idempotency, MemoryIdempotency
from hinoki.modules import Module, ModuleContext
from hinoki.orm import Model, field
from hinoki.orm.options import table
from hinoki.schema import computed_field
from hinoki.settings import AppSettings
from hinoki.wsgi import WSGIAdapter

DATABASE = os.environ.get("EXP_DATABASE", "sqlite://handlerexit.sqlite3")
MARK = os.environ.get("EXP_LOG", os.devnull)


class Abort(BaseException):
    """What a library that does not want to be caught raises."""


def finish(kind: str) -> None:
    if kind == "exit":
        sys.exit(3)
    if kind == "cancel":
        raise asyncio.CancelledError
    if kind == "custom":
        raise Abort("stop")
    if kind == "interrupt":
        raise KeyboardInterrupt


async def finish_child() -> None:
    child = asyncio.ensure_future(asyncio.sleep(30))
    await asyncio.sleep(0)
    child.cancel()
    await child


@table("exits")
class Exit(Model):
    kind: str = field(primary_key=True)


class Notes(Module):
    name = "handler-exit-notes"
    requires: ClassVar[tuple[type[Module], ...]] = (DatabaseModule,)

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        database = ctx.get(Database)
        await database.aexecute(
            "create table if not exists exits (kind text primary key)"
        )
        await database.aexecute("delete from exits")
        yield
        with Path(MARK).open("a") as mark:
            mark.write("closed\n")


class Data(Schema):
    kind: str


class Shown(Schema):
    """Its computed field ends as ``kind`` says, while the answer is written."""

    kind: str

    @computed_field
    def label(self) -> str:
        finish(self.kind)
        return self.kind


class Tokens(BearerAuth[str]):
    def resolve_token(self, token: str) -> Caller[str] | None:
        return Caller("ada", "ada")


class Breaking(BearerAuth[str]):
    """A guard that fails the way the token says."""

    def resolve_token(self, token: str) -> Caller[str] | None:
        finish(token)
        return None


class SlowBreaking(BearerAuth[str]):
    """The same after a wait only asyncio can run: the lane hands it over."""

    async def resolve_token(self, token: str) -> Caller[str] | None:
        await asyncio.sleep(0.001)
        finish(token)
        return None


class Pass(Middleware):
    async def __call__(
        self, request: MiddlewareRequest, call_next: Next
    ) -> http.Response:
        answer = await call_next()
        return answer.with_header("x-passed", str(answer.status))


@http.get("/ok")
async def ok() -> dict[str, bool]:
    return {"ok": True}


@http.get("/sync/{kind}")
def sync(kind: str) -> str:
    finish(kind)
    return kind


@http.get("/direct-exit")
async def direct_exit() -> str:
    raise SystemExit(3)


@http.get("/direct-cancel")
async def direct_cancel() -> str:
    raise asyncio.CancelledError


@http.get("/direct-custom")
async def direct_custom() -> str:
    raise Abort("stop")


@http.get("/shown-exit")
async def shown_exit() -> Shown:
    return Shown(kind="exit")


@http.get("/shown/{kind}")
async def shown(kind: str) -> Shown:
    return Shown(kind=kind)


@http.get("/shown-list/{kind}")
async def shown_list(kind: str) -> list[Shown]:
    return [Shown(kind=kind)]


@http.get("/shown-guarded/{kind}", access=Access(Tokens()))
async def shown_guarded(kind: str) -> list[Shown]:
    return [Shown(kind=kind)]


@http.get("/shown-request/{kind}")
async def shown_request(request: Request, kind: str) -> Shown:
    return Shown(kind=kind)


@http.get("/direct/{kind}")
async def direct(kind: str) -> str:
    finish(kind)
    return kind


@http.get("/waited/{kind}")
async def waited(kind: str) -> str:
    await Exit.all().acount()
    finish(kind)
    return kind


@http.get("/foreign/{kind}")
async def foreign(kind: str) -> str:
    await asyncio.sleep(0)
    if kind == "child":
        await finish_child()
    finish(kind)
    return kind


@http.get("/guarded/{kind}", access=Access(Tokens()))
async def guarded(kind: str) -> str:
    finish(kind)
    return kind


@http.get("/guard", access=Access(Breaking()))
async def guard() -> str:
    return "never"


@http.get("/slow-guard", access=Access(SlowBreaking()))
async def slow_guard() -> str:
    return "never"


@http.post("/body", access=Access(Tokens()))
async def body(data: Data, who: Caller[str]) -> str:
    finish(data.kind)
    return who.id


@http.get("/request/{kind}", middleware=[Pass()])
async def request(request: Request, kind: str) -> str:
    finish(kind)
    return kind


@http.post(
    "/idempotent/{kind}",
    idempotent=Idempotency(storage=MemoryIdempotency(), scope="global"),
)
async def idempotent(kind: str) -> str:
    finish(kind)
    return kind


@http.post("/atomic", atomic=True)
async def atomic(data: Data) -> str:
    await Exit.acreate(kind=data.kind)
    finish(data.kind)
    return data.kind


@http.post("/atomic-sync", atomic=True)
def atomic_sync(data: Data) -> str:
    Exit.create(kind=data.kind)
    finish(data.kind)
    return data.kind


@http.get("/rows")
async def rows() -> int:
    return await Exit.all().acount()


@http.get("/stream/{kind}")
async def stream(kind: str) -> Stream:
    async def source() -> AsyncIterator[str]:
        yield "first"
        finish(kind)

    return Stream(source(), content_type="text/plain")


@http.get("/stream-sync/{kind}")
async def stream_sync(kind: str) -> Stream:
    def source() -> Iterator[str]:
        yield "first"
        finish(kind)

    return Stream(source(), content_type="text/plain")


@http.get("/events/{kind}")
async def events(kind: str) -> EventStream:
    async def source() -> AsyncIterator[Event]:
        yield Event("first")
        finish(kind)

    return EventStream(source(), keepalive=5)


@http.get("/hang")
async def hang(request: Request) -> str:
    """Waits until it is cancelled, then keeps the cancellation."""
    try:
        await asyncio.sleep(30)
    finally:
        await asyncio.sleep(0)
    return "never"


@http.get("/task-exit")
async def task_exit() -> str:
    """``SystemExit`` in a task the application started itself."""

    async def leave() -> None:
        sys.exit(3)

    leaving = asyncio.ensure_future(leave())
    await asyncio.sleep(0.05)
    return str(leaving.done())


@http.websocket("/socket/{kind}")
async def socket(kind: str, socket: http.WebSocket) -> None:
    finish(kind)


@http.websocket("/socket-guard", access=Access(Breaking()))
async def socket_guard(socket: http.WebSocket) -> None:
    raise AssertionError("the guard refuses every caller")


PLAIN: list[Callable[..., Any]] = [
    ok, sync, direct_exit, direct_cancel, direct_custom, direct, waited, foreign,
    guarded, guard, slow_guard, body, request, idempotent, atomic, atomic_sync, rows,
    shown_exit, shown, shown_list, shown_guarded, shown_request,
]  # fmt: skip

app = Hinoki(
    include=[
        *PLAIN,
        stream,
        stream_sync,
        events,
        hang,
        task_exit,
        socket,
        socket_guard,
    ],
    modules=[DatabaseModule(DATABASE), Notes()],
    settings=AppSettings.load(overrides={"allowed_hosts": ("127.0.0.1",)}),
)


def leaving_formatter(_event: ErrorEvent) -> http.Response:
    sys.exit(3)


formatted = Hinoki(include=[ok, sync, direct], error_formatter=leaving_formatter)

wrapped = WSGIAdapter(
    Hinoki(include=[*PLAIN, task_exit], modules=[DatabaseModule(DATABASE), Notes()])
)


def plain_wsgi(environ: dict[str, Any], start_response: Any) -> Iterable[bytes]:
    """A WSGI callable that is not Hinoki; ``/body/<kind>`` fails after a piece."""
    place, _, kind = environ["PATH_INFO"].strip("/").partition("/")
    if place == "call":
        finish(kind)
    start_response("200 OK", [("content-type", "text/plain")])
    return pieces(kind if place == "body" else "")


def pieces(kind: str) -> Iterator[bytes]:
    yield b"first"
    finish(kind)
