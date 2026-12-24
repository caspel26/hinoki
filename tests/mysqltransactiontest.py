"""MySQL and MariaDB transaction state, value metadata and unique conflicts."""

import asyncio
import contextvars
from collections.abc import AsyncIterator
from contextlib import suppress
from decimal import Decimal
from typing import Any

import pytest

from hinoki.db import Database, DatabaseError, LockNotAvailable, UniqueViolation
from hinoki.errors import FieldError
from hinoki.orm import Avg, Max, Min, Model, Sum, field, use_database
from tests.lockingsupport import MARIADB, MYSQL


class Stock(Model, table="tx_stock"):
    id: int = field(primary_key=True)
    sku: str = field(unique=True, max_length=4)
    price: Decimal


@pytest.fixture(params=[MYSQL, MARIADB], ids=["mysql", "mariadb"])
async def db(request: pytest.FixtureRequest) -> AsyncIterator[Database]:
    url = request.param
    if not url:
        pytest.skip("missing database URL")
    sep = "&" if "?" in url else "?"
    database = await Database.connect(f"{url}{sep}client_found_rows=true", max_size=3)
    try:
        await database.aexecute("DROP TABLE IF EXISTS tx_stock")
        await database.aexecute(
            "CREATE TABLE tx_stock(id BIGINT PRIMARY KEY, "
            "sku VARCHAR(4) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin UNIQUE, "
            "price DECIMAL(14,2)) ENGINE=InnoDB"
        )
        await database.aexecute(
            "INSERT INTO tx_stock VALUES (1,'a',1.50),(2,'b',2.50),(3,'c',0)"
        )
        with use_database(database):
            yield database
        await database.aexecute("DROP TABLE tx_stock")
    finally:
        database.close()


async def test_changed_rows_even_when_url_requests_found_rows(db: Database) -> None:
    assert await db.aexecute("UPDATE tx_stock SET price=price WHERE id=1") == 0


async def test_decimal_results(db: Database) -> None:
    assert await Stock.filter(id__lt=3).aaggregate(
        total=Sum("price"), mean=Avg("price"), low=Min("price"), high=Max("price")
    ) == {
        "total": Decimal(4),
        "mean": Decimal("2"),
        "low": Decimal("1.5"),
        "high": Decimal("2.50"),
    }
    assert await db.afetch("SELECT CAST(1.50 AS DECIMAL(14,2)) AS amount") == [
        {"amount": "1.50"}
    ]


async def test_binary_collation_is_text(db: Database) -> None:
    assert await db.afetch("SELECT sku FROM tx_stock WHERE id=1") == [{"sku": "a"}]
    assert (await Stock.aget(id=1)).sku == "a"


async def test_identical_update_returns_stored_row(db: Database) -> None:
    row = await Stock.aupsert(
        conflict_target="sku", id=4, sku="a", price=Decimal("1.50")
    )
    assert row is not None and row.id == 1
    assert (
        await Stock.aupsert(
            conflict_target="sku", update_fields=(), id=4, sku="a", price=Decimal(8)
        )
        is None
    )
    changed = await Stock.aupsert(
        conflict_target="sku", id=4, sku="a", price=Decimal(8)
    )
    assert changed is not None and changed.price == 8


@pytest.mark.parametrize("fields", [None, ()])
async def test_unrelated_unique_conflict_is_an_error(
    db: Database, fields: tuple[str, ...] | None
) -> None:
    with pytest.raises(UniqueViolation):
        await Stock.aupsert(
            conflict_target="sku",
            update_fields=fields,
            id=1,
            sku="new",
            price=Decimal(9),
            returning=False,
        )
    assert (await Stock.aget(id=1)).price == Decimal("1.50")
    with pytest.raises(UniqueViolation):
        await Stock.abulk_upsert(
            [
                {"id": 4, "sku": "d", "price": Decimal(2)},
                {"id": 1, "sku": "new", "price": Decimal(9)},
            ],
            conflict_target="sku",
            update_fields=fields,
        )
    assert await Stock.all().acount() == 3


async def contend(
    db: Database, barrier: asyncio.Barrier, key: int, nested: bool
) -> None:
    sql = "UPDATE tx_stock SET price=price+1 WHERE id=?"
    async with db.atomic():
        await db.aexecute(sql, key)
        await barrier.wait()
        with suppress(DatabaseError):
            if nested:
                async with db.atomic():
                    await db.aexecute(sql, 3 - key)
            else:
                await db.aexecute(sql, 3 - key)
        if not nested:
            await db.aexecute(sql, 3)


@pytest.mark.parametrize("nested", [True, False])
async def test_caught_deadlock_cannot_commit(db: Database, nested: bool) -> None:
    barrier = asyncio.Barrier(2)
    async with asyncio.timeout(10):
        outcomes = await asyncio.gather(
            contend(db, barrier, 1, nested),
            contend(db, barrier, 2, nested),
            return_exceptions=True,
        )
    assert outcomes.count(None) == 1
    assert any(isinstance(err, DatabaseError) for err in outcomes)
    assert (await Stock.aget(id=3)).price == int(not nested)


async def test_implicit_commit_stops_the_transaction(db: Database) -> None:
    with pytest.raises(DatabaseError):
        await write_after_commit(db)
    assert (await Stock.aget(id=3)).price == 0


async def time_out(db: Database) -> None:
    async with db.atomic():
        await db.aexecute("SET SESSION innodb_lock_wait_timeout=1")
        with pytest.raises(LockNotAvailable):
            await db.aexecute("UPDATE tx_stock SET price=5 WHERE id=1")
        await db.aexecute("UPDATE tx_stock SET price=7 WHERE id=2")


async def test_statement_only_timeout_keeps_transaction(db: Database) -> None:
    if (await db.afetch("SELECT @@innodb_rollback_on_timeout AS flag"))[0]["flag"]:
        pytest.skip("server rolls back the entire transaction")
    async with db.atomic():
        await db.aexecute("UPDATE tx_stock SET price=6 WHERE id=1")
        await asyncio.create_task(time_out(db), context=contextvars.Context())
    assert (await Stock.aget(id=2)).price == 7


async def test_non_unique_target_cannot_select_an_unrelated_row(db: Database) -> None:
    with pytest.raises(FieldError, match="unique"):
        await Stock.aupsert(
            conflict_target="price", id=1, sku="z", price=Decimal("2.50")
        )
    assert (await Stock.aget(id=2)).sku == "b"


async def test_upsert_insert_and_bulk_counts(db: Database) -> None:
    row = await Stock.aupsert(
        conflict_target="sku", update_fields=(), id=4, sku="d", price=Decimal(5)
    )
    assert row is not None and row.id == 4
    affected = await Stock.abulk_upsert(
        [
            {"id": 5, "sku": "e", "price": Decimal(5)},
            {"id": 6, "sku": "a", "price": Decimal(4)},
            {"id": 7, "sku": "d", "price": Decimal(5)},
        ],
        conflict_target="sku",
        batch_size=2,
    )
    assert affected == 3
    assert (await Stock.aget(id=1)).price == 4


@pytest.mark.parametrize("key", [("sku", "a"), ("id", 1), ("sku", "new")])
async def test_concurrent_upserts_of_one_key_do_not_deadlock(
    db: Database, key: tuple[str, str | int]
) -> None:
    target, value = key
    row: dict[str, Any] = {
        "id": 1 if value in ("a", 1) else 9,
        "sku": "a" if value == 1 else value,
    }
    for _ in range(10):
        await db.aexecute("DELETE FROM tx_stock WHERE sku='new'")
        await asyncio.gather(
            *(
                Stock.aupsert(
                    conflict_target=target,
                    price=Decimal(number),
                    returning=False,
                    **row,
                )
                for number in range(3)
            )
        )
    assert await Stock.all().acount() == (4 if value == "new" else 3)


async def write_after_commit(db: Database) -> None:
    async with db.atomic():
        with suppress(DatabaseError):
            await db.aexecute("COMMIT")
        await db.aexecute("UPDATE tx_stock SET price=9 WHERE id=3")
