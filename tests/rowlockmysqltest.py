"""Row locks and update expressions on real MySQL and MariaDB servers."""

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal

import pytest

from hinoki.db import Database, DatabaseError, LockNotAvailable
from hinoki.errors import FieldError, ModelValidationError
from hinoki.orm import F
from tests.lockingsupport import MARIADB, MYSQL, Author, Post, prepared

URLS = [
    pytest.param(
        url,
        marks=pytest.mark.skipif(url is None, reason=f"no {name} database URL"),
        id=name,
    )
    for name, url in (("mysql", MYSQL), ("mariadb", MARIADB))
]


@pytest.fixture(params=URLS)
async def db(request: pytest.FixtureRequest) -> AsyncIterator[Database]:
    async for database in prepared(request.param):
        await Author.acreate(id=1, country="IT")
        for key in range(1, 11):
            await Post.acreate(id=key, author_id=1, state="ready", stock=1)
        yield database


async def hold(
    db: Database, locked: asyncio.Event, release: asyncio.Event, taken: list[list[int]]
) -> None:
    async with db.atomic():
        query = Post.filter(state="ready").order_by("id").limit(3)
        taken.append([row.id for row in await query.for_update(skip_locked=True)])
        locked.set()
        await release.wait()


async def attempt(db: Database) -> None:
    async with db.atomic():
        await Post.filter(id=1).for_update(nowait=True).aget()


async def test_locks_between_two_connections(db: Database) -> None:
    release = asyncio.Event()
    taken: list[list[int]] = []
    workers = []
    for _ in range(2):
        locked = asyncio.Event()
        workers.append(asyncio.create_task(hold(db, locked, release, taken)))
        await asyncio.wait_for(locked.wait(), 5)
    try:
        with pytest.raises(LockNotAvailable):
            await attempt(db)
    finally:
        release.set()
        await asyncio.gather(*workers)
    assert taken == [[1, 2, 3], [4, 5, 6]]


async def test_a_joined_query_cannot_lock(db: Database) -> None:
    async with db.atomic():
        with pytest.raises(FieldError, match="cannot lock a joined query"):
            await Post.all().select_related("author").for_update()


async def test_expressions_read_back_checked_and_bounded(db: Database) -> None:
    rows = await Post.filter(id=1, stock__gte=1).aupdate(
        {"stock": F("stock") - 1, "score": F("score") + 5}
    )
    assert (rows[0].stock, rows[0].score) == (0, 5)
    with pytest.raises(ModelValidationError):
        await Post.filter(id=1).aupdate({"stock": F("stock") - 1}, returning=False)
    assert (await Post.aget(id=1)).stock == 0
    await Post.aupdate(id=1, score=2**63 - 1)
    with pytest.raises(DatabaseError) as failure:
        await Post.aupdate(id=1, score=F("score") + 1)
    assert failure.value.sqlstate == "22003"
    others = await Post.exclude(id=1).aupdate({"cost": F("cost") + Decimal("1")})
    assert len(others) == 9
