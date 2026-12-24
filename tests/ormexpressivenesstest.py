"""ORM expressiveness: Q(...), aupsert/upsert, and typed aggregations."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar
from uuid import UUID, uuid4

import pytest

from hinoki import core, db
from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import (
    Avg,
    Count,
    ManyToMany,
    Max,
    Min,
    Model,
    Q,
    Sum,
    field,
    many_to_many,
    use_database,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.utils import utc_now


class Category(Model, table="expr_categories"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    name: str = field(max_length=64, unique=True)


class Tag(Model, table="expr_tags"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    label: str = field(max_length=32)


@db.timestamps()
@db.soft_delete()
class Item(Model, table="expr_items"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    sku: str = field(max_length=32, unique=True)
    category: str = field(max_length=32)
    qty: int = 0
    price: float = 0.0
    note: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    deleted_at: datetime | None = None
    tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag)


class DecimalOrder(Model, table="expr_decimal_orders"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    amount: Decimal


@pytest.fixture
async def sqlite_db(tmp_path: Path) -> AsyncIterator[Database]:
    db_file = tmp_path / "orm_expr.db"
    database = await Database.connect(f"sqlite://{db_file}")
    models: list[type[Model]] = [Category, Tag, Item, DecimalOrder]
    for model in models:
        await database.aexecute(
            create_table_sql(model.__table__, table_state(model), "sqlite")
        )
    try:
        with use_database(database):
            yield database
    finally:
        database.close()


async def test_q_boolean_composition_and_null_semantics(
    sqlite_db: Database,
) -> None:
    await Item.acreate(sku="A1", category="books", qty=5, price=10.0, note="good")
    await Item.acreate(sku="A2", category="books", qty=20, price=30.0, note=None)
    await Item.acreate(sku="B1", category="music", qty=15, price=12.0, note="sale")
    await Item.acreate(sku="C1", category="games", qty=2, price=50.0, note="rare")

    rows = await Item.filter(
        (Q(category="books") & Q(qty__gte=10)) | Q(sku="C1")
    ).order_by("sku")
    assert [r.sku for r in rows] == ["A2", "C1"]

    # ~Q preserves SQL NULL-safe IS NOT TRUE semantics (includes note=None).
    not_sale = await Item.filter(~Q(note="sale")).order_by("sku")
    assert [r.sku for r in not_sale] == ["A1", "A2", "C1"]

    # Exclude with Q and keyword filters together.
    filtered = await Item.exclude(Q(category="games") | Q(qty__lt=10)).order_by("sku")
    assert [r.sku for r in filtered] == ["A2", "B1"]


def test_q_rejects_m2m_and_excessive_depth_and_keeps_params_bound() -> None:
    with pytest.raises(FieldError, match="many-to-many"):
        Item.filter(Q(tags__label="sale"))

    deep = Q(sku="x")
    for _ in range(18):
        deep = Q(deep, Q(sku="y"), connector="OR")
    with pytest.raises(ValueError, match="depth"):
        Item.filter(deep).compile(dialect="postgres")

    sql, params = Item.filter(
        Q(sku="'; DROP TABLE expr_items; --") | Q(qty__gt=5)
    ).compile(dialect="postgres")
    assert "DROP TABLE" not in sql
    assert "OR" in sql
    assert params == ["'; DROP TABLE expr_items; --", 5]


async def test_aupsert_and_abulk_upsert_on_sqlite(sqlite_db: Database) -> None:
    created = await Item.aupsert(
        conflict_target="sku",
        sku="SKU-1",
        category="books",
        qty=3,
        price=9.5,
    )
    assert created is not None
    assert created.qty == 3
    first_created_at = created.created_at
    first_updated_at = created.updated_at

    # Conflict updates non-conflict fields and updated_at, preserving created_at.
    updated = await Item.aupsert(
        conflict_target="sku",
        sku="SKU-1",
        category="books",
        qty=10,
        price=12.0,
    )
    assert updated is not None
    assert updated.id == created.id
    assert updated.qty == 10
    assert updated.price == 12.0
    assert updated.created_at == first_created_at
    assert updated.updated_at is not None
    assert first_updated_at is not None
    assert updated.updated_at >= first_updated_at

    # DO NOTHING on conflict returns None.
    ignored = await Item.aupsert(
        conflict_target="sku",
        update_fields=(),
        sku="SKU-1",
        category="music",
        qty=99,
        price=99.0,
    )
    assert ignored is None
    reloaded = await Item.filter(sku="SKU-1").aget()
    assert reloaded.qty == 10
    assert reloaded.category == "books"

    # Explicit update_fields only touches those fields (+ updated_at).
    partial = await Item.aupsert(
        conflict_target="sku",
        update_fields=("qty",),
        sku="SKU-1",
        category="ignored_cat",
        qty=42,
        price=999.0,
    )
    assert partial is not None
    assert partial.qty == 42
    assert partial.category == "books"
    assert partial.price == 12.0

    # Bulk upsert inserts new and updates existing in batches.
    affected = await Item.abulk_upsert(
        [
            {"sku": "SKU-1", "category": "books", "qty": 50, "price": 15.0},
            {"sku": "SKU-2", "category": "music", "qty": 5, "price": 20.0},
            {"sku": "SKU-3", "category": "games", "qty": 8, "price": 30.0},
        ],
        conflict_target="sku",
        batch_size=2,
    )
    assert affected == 3
    assert await Item.all().acount() == 3

    with pytest.raises(FieldError, match="conflict_target"):
        await Item.aupsert(conflict_target=(), sku="X", category="y")
    with pytest.raises(FieldError, match="no field"):
        await Item.aupsert(conflict_target="missing_col", sku="X", category="y")


def test_upsert_sql_dialects() -> None:
    pg_sql, pg_params = core.compile_upsert(
        "expr_items",
        ["sku", "qty"],
        [["A", 1]],
        ["sku"],
        ["qty"],
        returning=["id"],
        dialect="postgres",
    )
    assert 'ON CONFLICT ("sku") DO UPDATE SET "qty" = EXCLUDED."qty"' in pg_sql
    assert 'RETURNING "id"' in pg_sql
    assert pg_params == ["A", 1]

    my_sql, _ = core.compile_upsert(
        "expr_items",
        ["sku", "qty"],
        [["A", 1]],
        ["sku"],
        ["qty"],
        dialect="mysql",
    )
    assert "ON DUPLICATE KEY UPDATE `qty` = VALUES(`qty`)" in my_sql


async def test_typed_aggregations_and_group_by(sqlite_db: Database) -> None:
    # Empty queryset returns safe zero/None values.
    assert await Item.all().asum("qty") is None
    empty_agg = await Item.all().aaggregate(
        total=Count(), sum_qty=Sum("qty"), min_p=Min("price")
    )
    assert empty_agg == {"total": 0, "sum_qty": None, "min_p": None}

    a = await Item.acreate(sku="I1", category="books", qty=4, price=10.5)
    await Item.acreate(sku="I2", category="books", qty=6, price=19.5)
    await Item.acreate(sku="I3", category="music", qty=10, price=25.0)
    deleted = await Item.acreate(sku="I4", category="books", qty=100, price=999.0)
    await deleted.asoft_delete()

    # Soft-deleted rows are excluded automatically.
    assert await Item.all().asum("qty") == 20
    assert isinstance(await Item.all().asum("qty"), int)
    assert await Item.all().aavg("price") == pytest.approx(55.0 / 3)
    assert await Item.all().amin("qty") == 4
    assert await Item.all().amax("price") == 25.0
    assert isinstance(await Item.all().amax("created_at"), datetime)
    assert a.created_at is not None

    grouped = (
        await Item.all()
        .group_by("category")
        .order_by("-total_qty", "category")
        .limit(2)
        .aaggregate(
            n=Count(),
            total_qty=Sum("qty"),
            avg_price=Avg("price"),
            max_price=Max("price"),
        )
    )
    assert grouped == [
        {
            "category": "books",
            "n": 2,
            "total_qty": 10,
            "avg_price": 15.0,
            "max_price": 19.5,
        },
        {
            "category": "music",
            "n": 1,
            "total_qty": 10,
            "avg_price": 25.0,
            "max_price": 25.0,
        },
    ]

    with pytest.raises(FieldError, match="int, float or Decimal"):
        await Item.all().asum("sku")
    with pytest.raises(FieldError, match="SQLite"):
        await DecimalOrder.all().asum("amount")


async def test_nested_constant_groups_do_not_allow_unfiltered_delete(
    sqlite_db: Database,
) -> None:
    await Tag.acreate(label="keep")
    broad = Q(label="other") | (Q(id__not_in=[]) & ~Q(id__in=[]))
    for group in (broad, ~(Q(label="other") & Q(id__in=[]))):
        with pytest.raises(FieldError, match="at least one condition"):
            await Tag.filter(group).adelete()
    assert await Tag.filter(broad & Q(label="other")).adelete() == 0
    assert await Tag.all().acount() == 1


async def test_empty_bulk_upsert_needs_no_database() -> None:
    assert await Tag.abulk_upsert([], conflict_target="id") == 0


def test_empty_sync_bulk_upsert_needs_no_database() -> None:
    assert Tag.bulk_upsert([], conflict_target="id") == 0
