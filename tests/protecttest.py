"""``OnDelete.PROTECT`` refuses a delete that ``RESTRICT`` would let through, and
the size bound of a python cascade is set per model or per call."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from hinoki import Hinoki, db
from hinoki.blocking import run_sync
from hinoki.db import Database, DatabaseModule
from hinoki.errors import CascadeTooLarge, ProtectedError, RegistrationError
from hinoki.orm import (
    Model,
    OnDelete,
    current_database,
    field,
    foreign_key,
    use_database,
)


class Owner(Model, table="pr_owner"):
    id: int = field(primary_key=True)


class Asset(Model, table="pr_asset"):
    id: int = field(primary_key=True)
    owner_id: int = foreign_key(Owner, on_delete=OnDelete.CASCADE, enforce="python")


class Seal(Model, table="pr_seal"):
    id: int = field(primary_key=True)
    owner_id: int = foreign_key(Owner, on_delete=OnDelete.CASCADE, enforce="python")
    asset_id: int = foreign_key(Asset, on_delete=OnDelete.PROTECT, enforce="python")


class Crowd(Model, table="pr_crowd"):
    __max_cascade_rows__ = 3
    id: int = field(primary_key=True)


class Guest(Model, table="pr_guest"):
    id: int = field(primary_key=True)
    crowd_id: int = foreign_key(Crowd, on_delete=OnDelete.CASCADE, enforce="python")


DDL = (
    "CREATE TABLE pr_owner (id INTEGER PRIMARY KEY)",
    "CREATE TABLE pr_asset (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL)",
    "CREATE TABLE pr_seal (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, "
    "asset_id INTEGER NOT NULL)",
    "CREATE TABLE pr_crowd (id INTEGER PRIMARY KEY)",
    "CREATE TABLE pr_guest (id INTEGER PRIMARY KEY, crowd_id INTEGER NOT NULL)",
)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    opened = await Database.connect(f"sqlite://{tmp_path}/p.sqlite3")
    for statement in DDL:
        await opened.aexecute(statement)
    try:
        with use_database(opened):
            yield opened
    finally:
        opened.close()


async def test_protect_refuses_even_when_the_child_would_be_deleted_too(
    database: Database,
) -> None:
    await Owner.acreate(id=1)
    await Asset.acreate(id=1, owner_id=1)
    await Seal.acreate(id=1, owner_id=1, asset_id=1)
    with pytest.raises(ProtectedError, match=r"Seal\.asset_id"):
        async with database.atomic():
            await Owner.filter(id=1).adelete()
    assert await Owner.filter().acount() == 1
    assert await Asset.filter().acount() == 1
    assert await Seal.filter().acount() == 1


async def test_a_protected_row_with_no_referrer_is_deleted(database: Database) -> None:
    await Owner.acreate(id=1)
    await Asset.acreate(id=1, owner_id=1)
    async with database.atomic():
        assert await Owner.filter(id=1).adelete() == 1
    assert await Asset.filter().acount() == 0


def test_protect_is_enforced_in_python_only() -> None:
    with pytest.raises(RegistrationError, match='enforce="python"'):
        foreign_key(Owner, on_delete=OnDelete.PROTECT)


async def crowd_of(guests: int) -> None:
    await Crowd.acreate(id=1)
    for number in range(guests):
        await Guest.acreate(id=number + 1, crowd_id=1)


async def test_the_model_sets_its_own_bound(database: Database) -> None:
    await crowd_of(3)  # the crowd and three guests: four rows
    with pytest.raises(CascadeTooLarge, match="at most 3 rows"):
        async with database.atomic():
            await Crowd.filter(id=1).adelete()
    assert await Guest.filter().acount() == 3


@pytest.mark.parametrize("method", ["adelete", "ahard_delete"])
async def test_a_call_overrides_the_bound(database: Database, method: str) -> None:
    await crowd_of(3)
    async with database.atomic():
        assert await getattr(Crowd.filter(id=1), method)(max_cascade_rows=4) == 1
    assert await Guest.filter().acount() == 0


@pytest.mark.parametrize("limit", [0, -1, True, 1_000_001])
async def test_the_bound_stays_bounded(database: Database, limit: int) -> None:
    await crowd_of(1)
    with pytest.raises(ValueError, match="max_cascade_rows"):
        async with database.atomic():
            await Crowd.filter(id=1).adelete(max_cascade_rows=limit)


@pytest.mark.parametrize("method", ["delete", "hard_delete"])
def test_the_sync_twins_take_the_bound(tmp_path: Path, method: str) -> None:
    app = Hinoki(modules=[DatabaseModule(f"sqlite://{tmp_path}/s.sqlite3")])
    with app.blocking():
        for statement in DDL:
            run_sync(current_database().aexecute(statement))
        Crowd.create(id=1)
        for number in range(3):
            Guest.create(id=number + 1, crowd_id=1)
        with db.atomic():
            assert getattr(Crowd.filter(id=1), method)(max_cascade_rows=4) == 1
        assert Guest.filter().count() == 0


@pytest.mark.parametrize("limit", [0, True, 1_000_001, "10"])
def test_a_bad_model_bound_is_refused_at_declaration(limit: object) -> None:
    with pytest.raises(RegistrationError, match="__max_cascade_rows__"):
        type(
            "BadBound",
            (Model,),
            {
                "__annotations__": {"id": int},
                "id": field(primary_key=True),
                "__max_cascade_rows__": limit,
            },
            table="pr_bad_bound",
        )
