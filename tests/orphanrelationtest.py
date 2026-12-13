"""A foreign key that names no row loads as ``None``, on both row builders."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki.db import Database
from hinoki.errors import RelationNotLoaded
from hinoki.orm import Model, OnDelete, field, foreign_key, use_database
from hinoki.orm.queryset import QuerySet


class Tier(Model, table="or_tier"):
    id: int = field(primary_key=True)
    name: str


class Account(Model, table="or_account"):
    id: int = field(primary_key=True)
    tier_id: int = foreign_key(Tier, on_delete=OnDelete.RESTRICT, enforce="python")


class PythonBuilt(QuerySet[Account]):
    """Overriding ``build`` keeps the rows off the native builder."""

    def build(self, row: dict[str, object]) -> Account:
        return super().build(row)


DDL = (
    "CREATE TABLE or_tier (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
    "CREATE TABLE or_account (id INTEGER PRIMARY KEY, tier_id INTEGER NOT NULL)",
    "INSERT INTO or_tier VALUES (1, 'gold'), (2, 'silver')",
    "INSERT INTO or_account VALUES (1, 1), (2, 99)",
)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    opened = await Database.connect(f"sqlite://{tmp_path}/o.sqlite3")
    for statement in DDL:
        await opened.aexecute(statement)
    try:
        with use_database(opened):
            yield opened
    finally:
        opened.close()


def queries() -> dict[str, QuerySet[Account]]:
    return {
        "native": Account.filter().select_related("tier"),
        "python": PythonBuilt(Account).select_related("tier"),
        "prefetch": Account.filter().prefetch_related("tier"),
    }


@pytest.mark.parametrize("path", ["native", "python", "prefetch"])
async def test_a_key_that_names_no_row_reads_as_none(
    database: Database, path: str
) -> None:
    found, orphan = await queries()[path].order_by("id")
    assert found.tier.name == "gold"  # type: ignore[attr-defined]
    assert orphan.tier is None  # type: ignore[attr-defined]
    assert orphan.tier_id == 99


@pytest.mark.parametrize("path", ["native", "python", "prefetch"])
async def test_changing_the_key_of_an_orphan_still_asks_for_a_new_load(
    database: Database, path: str
) -> None:
    orphan = (await queries()[path].order_by("id"))[1]
    orphan.tier_id = 2
    with pytest.raises(RelationNotLoaded, match="loaded for another tier_id"):
        _ = orphan.tier  # type: ignore[attr-defined]
