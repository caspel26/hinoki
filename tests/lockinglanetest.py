"""``exclude``, ``for_update`` and update expressions on Kiso, whose native lane
drives provable handlers without an asyncio task. ``native_dispatch=False`` is
the oracle: both must answer alike."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from hinoki import API, Hinoki, Schema, http
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ModelValidationError
from hinoki.orm import F, QuerySet
from hinoki.resources import crud
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativeproof import native_refusal
from tests.kisoservertest import JSON, Received, fetch
from tests.lockingsupport import (
    BACKENDS,
    Author,
    Post,
    PostOut,
    backend_url,
    prepared,
)


class Amount(Schema):
    amount: int = 0


@http.get("/rest")
async def rest() -> dict[str, list[int]]:
    rows = await Post.exclude(author__country="IT").order_by("id")
    return {"ids": [row.id for row in rows]}


@http.get("/open")
async def open_rows() -> dict[str, int]:
    return {"count": await Post.filter(score__gte=0).exclude(id=1).acount()}


@http.post("/take/{item}", atomic=True)
async def take(item: int, body: Amount) -> dict[str, int]:
    row = await Post.aupdate(id=item, stock=F("stock") - body.amount)
    return {"stock": row.stock}


@http.post("/careful/{item}", atomic=True)
async def careful(item: int, body: Amount) -> dict[str, int]:
    await Post.aupdate(id=item, title="seen")
    try:
        await Post.aupdate(id=item, stock=F("stock") - body.amount)
    except ModelValidationError:
        row = await Post.aget(id=item)
        return {"stock": row.stock}
    return {"stock": -1}


@http.post("/bump/{item}", atomic=True)
async def bump(item: int, body: Amount) -> dict[str, float]:
    rows = await Post.filter(id=item).aupdate({"ratio": F("ratio") + body.amount})
    return {"ratio": rows[0].ratio}


@http.post("/spend/{item}")
async def spend(item: int, body: Amount) -> dict[str, int]:
    """Not atomic: the checked update opens its own transaction in the lane."""
    row = await Post.aupdate(id=item, stock=F("stock") - body.amount)
    return {"stock": row.stock}


@http.post("/locked/{item}", atomic=True)
async def locked(item: int, body: Amount) -> dict[str, int]:
    row = await Post.filter(id=item).for_update().aget()
    return {"stock": row.stock}


@http.get("/unlocked/{item}")
async def unlocked(item: int) -> dict[str, int]:
    row = await Post.filter(id=item).for_update().aget()
    return {"stock": row.stock}


@http.get("/counted", atomic=True)
async def counted() -> dict[str, int]:
    return {"count": await Post.all().for_update().acount()}


@crud(Post, path="/locked-resource", read=PostOut)
class LockedResource(API):
    async def get_queryset(self, principal: Any) -> QuerySet[Post]:
        return Post.all().for_update()


ROUTES: list[Any] = [
    rest,
    open_rows,
    take,
    careful,
    bump,
    spend,
    locked,
    unlocked,
    counted,
    LockedResource,
]
SENT: tuple[tuple[str, str, int | None], ...] = (
    ("GET", "/rest", None),
    ("GET", "/open", None),
    ("POST", "/take/1", 2),
    ("POST", "/take/1", 50),
    ("POST", "/careful/1", 100),
    ("POST", "/bump/1", 1),
    ("POST", "/locked/1", 0),
    ("GET", "/unlocked/1", None),
    ("GET", "/counted", None),
    ("POST", "/spend/1", 1),
    ("POST", "/spend/1", 50),
    ("GET", "/locked-resource", None),
    ("GET", "/locked-resource/1", None),
)


async def send(port: int, method: str, path: str, amount: int | None) -> Received:
    if amount is None:
        return await fetch(port, method, path)
    body = json.dumps({"amount": amount}).encode()
    headers = f"{JSON}content-length: {len(body)}\r\n"
    return await fetch(port, method, path, headers, body=body)


@pytest.fixture(params=BACKENDS)
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return backend_url(request.param, tmp_path)


@pytest.fixture
async def db(url: str) -> AsyncIterator[Database]:
    async for database in prepared(url):
        await Author.acreate(id=1, country="IT")
        await Post.acreate(id=1, author_id=1, stock=5)
        await Post.acreate(id=2, stock=1)
        yield database


async def serve(url: str, *, native: bool) -> tuple[list[Received], int]:
    app = Hinoki(modules=[DatabaseModule(url)], include=ROUTES)
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native)
    port = await worker.start()
    taken: list[bool] = []
    if worker.lane is not None:
        begin = worker.lane.start

        def recorded(request: Any) -> bool:
            started = begin(request)
            taken.append(bool(started))
            return started

        worker.lane.start = recorded  # type: ignore[method-assign]
    try:
        answers = [await send(port, *request) for request in SENT]
    finally:
        await worker.stop()
    return answers, taken.count(True)


def test_what_the_native_lane_proves() -> None:
    proven: tuple[Callable[..., Any], ...] = (rest, open_rows, take, bump, spend)
    for handler in proven:
        assert native_refusal(handler) is None, handler.__name__
    refused: tuple[Callable[..., Any], ...] = (locked, unlocked, counted)
    for handler in refused:
        assert native_refusal(handler) == "for_update is not a native query step"


@pytest.mark.parametrize("native", [False, True])
async def test_both_lanes_answer_alike(db: Database, url: str, native: bool) -> None:
    answers, taken = await serve(url, native=native)
    assert [answer.status for answer in answers] == [
        200, 200, 200, 422, 200, 200, 200, 500, 500, 200, 422, 500, 500,
    ]  # fmt: skip
    bodies = [answers[index].json() for index in (0, 1, 2, 4, 5, 6, 9)]
    assert bodies == [
        {"ids": [2]},
        {"count": 1},
        {"stock": 3},
        {"stock": 3},
        {"ratio": 1.0},
        {"stock": 3},
        {"stock": 2},
    ]
    row = await Post.aget(id=1)
    assert (row.stock, row.title, row.ratio) == (2, "seen", 1.0)
    # All but the three for_update handlers are driven, atomic writes included.
    assert taken == (8 if native else 0)
