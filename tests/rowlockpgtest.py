"""Row locks and update expressions between real PostgreSQL connections."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from typing import Annotated

import pytest

from hinoki import Field
from hinoki.db import Database, DatabaseError, LockNotAvailable
from hinoki.orm import F, Model, field, use_database
from tests.lockingsupport import POSTGRES, Author, Post, needs_postgres, prepared

pytestmark = needs_postgres
NOT_AVAILABLE = "55P03"
OUT_OF_RANGE = "22003"
STILL_BLOCKED = 0.5


class Narrow(Model, table="lk_narrow"):
    id: int = field(primary_key=True)
    small: int = 0
    ratio: float = 0.0
    price: Decimal = Decimal("0")
    checked: Annotated[int, Field(ge=0)] = 0


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    assert POSTGRES is not None
    async for database in prepared(POSTGRES, max_size=6):
        await database.aexecute("DROP TABLE IF EXISTS lk_narrow")
        # Hinoki creates bigint and unbounded numeric: bounded types need DDL.
        await database.aexecute(
            "CREATE TABLE lk_narrow (id bigint PRIMARY KEY, small int4 NOT NULL, "
            "ratio float8 NOT NULL, price numeric(5,2) NOT NULL, "
            "checked int4 NOT NULL)"
        )
        await Author.acreate(id=1, country="IT")
        for key in range(1, 11):
            await Post.acreate(id=key, author_id=1, state="ready")
        yield database
        await database.aexecute("DROP TABLE lk_narrow")


class Holding:
    """A second connection that locks rows and keeps them until released."""

    def __init__(self, db: Database, work: Callable[[], Awaitable[object]]) -> None:
        self.db = db
        self.work = work
        self.locked = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self) -> None:
        async with self.db.atomic():
            await self.work()
            self.locked.set()
            await self.release.wait()

    async def __aenter__(self) -> "Holding":
        self.task = asyncio.create_task(self.run())
        waiter = asyncio.create_task(self.locked.wait())
        await asyncio.wait({self.task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if self.task.done():
            waiter.cancel()
            await self.task
        return self

    async def __aexit__(self, *error: object) -> None:
        self.release.set()
        await asyncio.wait_for(self.task, 5)


def locking(key: int) -> Callable[[], Awaitable[object]]:
    return lambda: Post.filter(id=key).for_update().aget()


async def try_now(key: int) -> Post:
    return await Post.filter(id=key).for_update(nowait=True).aget()


async def in_savepoint(db: Database, key: int) -> Post:
    async with db.atomic():
        return await try_now(key)


async def test_nowait_raises_and_a_savepoint_keeps_the_transaction(
    db: Database,
) -> None:
    async with Holding(db, locking(1)), db.atomic():
        with pytest.raises(LockNotAvailable) as failure:
            await in_savepoint(db, 1)
        assert failure.value.sqlstate == NOT_AVAILABLE
        assert (await try_now(2)).id == 2


async def wait_briefly(db: Database) -> None:
    async with db.atomic():
        await db.aexecute("SET LOCAL lock_timeout = '100ms'")
        await Post.filter(id=1).for_update().aget()


async def test_a_lock_timeout_is_lock_not_available(db: Database) -> None:
    async with Holding(db, locking(1)):
        with pytest.raises(LockNotAvailable) as failure:
            await wait_briefly(db)
        assert failure.value.sqlstate == NOT_AVAILABLE


async def abort(db: Database) -> None:
    async with db.atomic():
        with pytest.raises(LockNotAvailable):
            await try_now(1)
        with pytest.raises(DatabaseError) as failure:
            await Post.aget(id=2)
        assert failure.value.sqlstate == "25P02"


async def test_without_a_savepoint_the_transaction_is_aborted(db: Database) -> None:
    async with Holding(db, locking(1)):
        with pytest.raises(DatabaseError, match="has been rolled back"):
            await abort(db)


async def test_a_joined_row_is_not_locked(db: Database) -> None:
    await Post.acreate(id=11, author_id=None)

    async def joined() -> None:
        rows = await Post.filter(id__in=[1, 11]).select_related("author").for_update()
        assert [row.author is None for row in rows] == [False, True]

    async with Holding(db, joined), db.atomic():
        found = await Author.filter(id=1).for_update(nowait=True).aget()
        assert found.country == "IT"
        with pytest.raises(LockNotAvailable):
            await in_savepoint(db, 1)


async def test_a_plain_lock_waits_and_reads_the_committed_row(db: Database) -> None:
    async def change() -> None:
        row = await Post.filter(id=1).for_update().aget()
        row.score = 42
        await row.asave()

    async def read() -> int:
        async with db.atomic():
            return (await Post.filter(id=1).for_update().aget()).score

    async with Holding(db, change):
        waiting = asyncio.create_task(read())
        done, _ = await asyncio.wait({waiting}, timeout=STILL_BLOCKED)
        assert not done
    assert await asyncio.wait_for(waiting, 5) == 42


async def test_two_workers_skip_each_others_rows(db: Database) -> None:
    taken: list[list[int]] = []

    async def take() -> None:
        query = Post.filter(state="ready").order_by("id").limit(3)
        taken.append([row.id for row in await query.for_update(skip_locked=True)])

    async with Holding(db, take), Holding(db, take):
        pass
    assert taken == [[1, 2, 3], [4, 5, 6]]


async def increment(db: Database) -> None:
    async with db.atomic():
        row = await Post.filter(id=1).for_update().aget()
        await asyncio.sleep(0)
        row.score += 1
        await row.asave()


async def test_locked_read_modify_write_loses_nothing(db: Database) -> None:
    await asyncio.wait_for(asyncio.gather(*(increment(db) for _ in range(20))), 20)
    assert (await Post.aget(id=1)).score == 20


async def test_concurrent_expressions_lose_nothing(db: Database) -> None:
    changes = (Post.aupdate(id=1, score=F("score") + 1) for _ in range(50))
    checked = (Post.aupdate(id=2, stock=F("stock") + 1) for _ in range(50))
    await asyncio.wait_for(asyncio.gather(*changes, *checked), 20)
    assert (await Post.aget(id=1)).score == 50
    assert (await Post.aget(id=2)).stock == 50


async def test_a_check_holds_under_concurrent_decrements(db: Database) -> None:
    await Post.aupdate(id=1, stock=5)
    changes = [Post.aupdate(id=1, stock=F("stock") - 1) for _ in range(12)]
    results = await asyncio.wait_for(
        asyncio.gather(*changes, return_exceptions=True), 20
    )
    assert sum(isinstance(result, Post) for result in results) == 5
    assert (await Post.aget(id=1)).stock == 0


@pytest.mark.parametrize("returning", [True, False])
@pytest.mark.parametrize(
    ("column", "start", "amount"),
    [
        ("small", 2**31 - 1, 1),
        ("price", Decimal("999.99"), Decimal("0.01")),
        ("checked", 2**31 - 1, 1),
    ],
)
async def test_overflow_is_the_databases_error(
    db: Database,
    column: str,
    start: int | Decimal,
    amount: int | Decimal,
    returning: bool,
) -> None:
    await Narrow.acreate(id=1, **{column: start})
    query = Narrow.filter(id=1)
    with pytest.raises(DatabaseError) as failure:
        await query.aupdate({column: F(column) + amount}, returning=returning)
    assert failure.value.sqlstate == OUT_OF_RANGE
    assert getattr(await query.aget(), column) == start


async def test_parameters_take_the_column_types(db: Database) -> None:
    await Narrow.acreate(id=1, small=1, ratio=1.0, price=Decimal("5.00"))
    (row,) = await Narrow.filter(id=1).aupdate(
        {
            "small": F("small") + 1,
            "ratio": F("ratio") + 2,
            "price": F("price") - Decimal("1.25"),
            "checked": F("checked") + 3,
        }
    )
    assert (row.small, row.ratio, row.price, row.checked) == (
        2,
        3.0,
        Decimal("3.75"),
        3,
    )
    (row,) = await Narrow.filter(id=1).aupdate(
        {"price": F("price") + 1, "ratio": F("ratio") - 0.5}
    )
    assert (row.price, row.ratio) == (Decimal("4.75"), 2.5)


async def test_a_lock_follows_the_database_of_the_transaction(db: Database) -> None:
    assert POSTGRES is not None
    other = await Database.connect(POSTGRES, max_size=1)
    try:
        async with db.atomic():
            with use_database(other), pytest.raises(DatabaseError, match="needs an"):
                await Post.filter(id=1).for_update()
    finally:
        other.close()
