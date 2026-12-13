"""``order_by("relation__column")`` sorts through a forward relation."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import ClassVar

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import Model, OnDelete, field, foreign_key, use_database
from hinoki.orm.relations import Related


class Maker(Model, table="ro_makers"):
    id: int = field(primary_key=True, default=0)
    name: str


class Gadget(Model, table="ro_gadgets"):
    id: int = field(primary_key=True, default=0)
    maker_id: int | None = foreign_key(Maker, on_delete=OnDelete.SET_NULL, default=None)
    title: str
    maker: ClassVar[Related[Maker | None]]


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = await Database.connect(f"sqlite://{tmp_path / 'ro.sqlite3'}", max_size=1)
    await database.aexecute(
        "CREATE TABLE ro_makers (id integer PRIMARY KEY, name text)"
    )
    await database.aexecute(
        "CREATE TABLE ro_gadgets (id integer PRIMARY KEY, maker_id integer, "
        "title text NOT NULL)"
    )
    await database.aexecute("INSERT INTO ro_makers VALUES (1, 'Zed'), (2, 'Acme')")
    await database.aexecute(
        "INSERT INTO ro_gadgets VALUES (1, 1, 'a'), (2, 2, 'b'), (3, NULL, 'c')"
    )
    yield database
    database.close()


async def test_rows_sort_by_a_related_column_and_keep_rows_without_one(
    database: Database,
) -> None:
    with use_database(database):
        ascending = await Gadget.all().order_by("maker__name")
        descending = await Gadget.all().order_by("-maker__name", "id")
        counted = await Gadget.all().order_by("maker__name").acount()
    assert [row.id for row in ascending] == [3, 2, 1]
    assert [row.id for row in descending] == [1, 2, 3]
    assert counted == 3


async def test_an_unknown_relation_or_column_is_refused() -> None:
    with pytest.raises(FieldError, match="not a forward relation"):
        Gadget.all().order_by("nope__name")
    with pytest.raises(FieldError, match="no field"):
        Gadget.all().order_by("maker__nope")
