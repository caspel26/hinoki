"""``startswith``, ``endswith`` and ``iexact``: case-insensitive and literal."""

import os
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.jsonvalue import JsonValue
from hinoki.orm import (
    ManyToMany,
    Model,
    OnDelete,
    Q,
    field,
    foreign_key,
    many_to_many,
    use_database,
)


class Shelf(Model, table="lookup_shelf"):
    id: int = field(primary_key=True)
    label: str


class Item(Model, table="lookup_item"):
    id: int = field(primary_key=True)
    name: str
    code: int = 0
    shelf_id: int = foreign_key(Shelf, on_delete=OnDelete.CASCADE)


NAMES = ("Alpha", "alphabet", "BetaAlpha", "50%_off", "50 off", "a\\b!c")

URLS = {
    "sqlite": "",
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL", ""),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL", ""),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL", ""),
}


@pytest.fixture(params=list(URLS))
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    dialect = request.param
    url = URLS[dialect] or (
        f"sqlite://{tmp_path}/lookup.db" if dialect == "sqlite" else ""
    )
    if not url:
        pytest.skip("missing database URL")
    database = await Database.connect(url)
    try:
        await database.aexecute("DROP TABLE IF EXISTS lookup_item")
        await database.aexecute("DROP TABLE IF EXISTS lookup_shelf")
        await database.aexecute(
            "CREATE TABLE lookup_shelf (id BIGINT PRIMARY KEY, label TEXT NOT NULL)"
        )
        await database.aexecute(
            "CREATE TABLE lookup_item (id BIGINT PRIMARY KEY, name TEXT NOT NULL, "
            "code BIGINT NOT NULL, shelf_id BIGINT NOT NULL)"
        )
        with use_database(database):
            await Shelf.acreate(id=1, label="Kitchen")
            for number, name in enumerate(NAMES, start=1):
                await Item.acreate(id=number, name=name, code=number, shelf_id=1)
            yield database
        await database.aexecute("DROP TABLE lookup_item")
        await database.aexecute("DROP TABLE lookup_shelf")
    finally:
        database.close()


@pytest.mark.parametrize(
    ("lookup", "value", "found"),
    [
        ("startswith", "ALPHA", {"Alpha", "alphabet"}),
        ("endswith", "alpha", {"Alpha", "BetaAlpha"}),
        ("iexact", "aLPHA", {"Alpha"}),
        ("startswith", "50%_", {"50%_off"}),
        ("endswith", "%_off", {"50%_off"}),
        ("iexact", "50%_off", {"50%_off"}),
        ("iexact", "50%", set()),
        ("endswith", "\\b!c", {"a\\b!c"}),
        ("startswith", "a\\", {"a\\b!c"}),
        ("startswith", "", set(NAMES)),
        ("iexact", "", set()),
    ],
)
async def test_lookups_are_case_insensitive_and_literal(
    db: Database, lookup: str, value: str, found: set[str]
) -> None:
    rows = await Item.filter(**{f"name__{lookup}": value})

    assert {row.name for row in rows} == found


async def test_lookups_work_through_relations_q_and_exclude(db: Database) -> None:
    assert len(await Item.filter(shelf__label__startswith="kit")) == len(NAMES)
    either = Q(name__iexact="alpha") | Q(name__endswith="bet")
    assert {r.name for r in await Item.filter(either)} == {"Alpha", "alphabet"}
    rest = await Item.all().exclude(name__startswith="alpha")
    assert {r.name for r in rest} == set(NAMES) - {"Alpha", "alphabet"}


async def test_lookups_match_the_text_of_a_number(db: Database) -> None:
    assert [r.code for r in await Item.filter(code__iexact="2")] == [2]


class Priced(Model, table="lookup_priced"):
    id: int = field(primary_key=True)
    price: Decimal
    extra: JsonValue
    secret: str = field(encrypted=True)


@pytest.mark.parametrize("lookup", ["startswith", "endswith", "iexact"])
@pytest.mark.parametrize("column", ["price", "extra", "secret"])
def test_lookups_are_refused_where_contains_is(lookup: str, column: str) -> None:
    value: Any = "1"
    with pytest.raises(FieldError, match=column):
        Priced.filter(**{f"{column}__{lookup}": value})


@pytest.mark.parametrize("lookup", ["startswith", "endswith", "iexact"])
def test_a_lookup_cannot_compare_with_none(lookup: str) -> None:
    with pytest.raises(FieldError, match="None"):
        Item.filter(**{f"name__{lookup}": None})


class Label(Model, table="lookup_label"):
    id: int = field(primary_key=True)
    slug: str


class Note(Model, table="lookup_note"):
    id: int = field(primary_key=True)
    labels: ClassVar[ManyToMany[Label]] = many_to_many(Label, related_name="notes")


async def test_lookups_work_across_a_many_to_many_link(tmp_path: Path) -> None:
    database = await Database.connect(f"sqlite://{tmp_path}/links.db")
    try:
        for statement in (
            "CREATE TABLE lookup_label (id INTEGER PRIMARY KEY, slug TEXT NOT NULL)",
            "CREATE TABLE lookup_note (id INTEGER PRIMARY KEY)",
            "CREATE TABLE lookup_note_labels (id TEXT PRIMARY KEY, "
            "note_id INTEGER NOT NULL, label_id INTEGER NOT NULL, "
            "UNIQUE (note_id, label_id))",
        ):
            await database.aexecute(statement)
        with use_database(database):
            label = await Label.acreate(id=1, slug="rust")
            note = await Note.acreate(id=1)
            await note.labels.aadd(label)

            starting = await Note.filter(labels__slug__startswith="RU")
            exact = await Note.filter(labels__slug__iexact="ru")
            assert ([n.id for n in starting], list(exact)) == ([1], [])
    finally:
        database.close()
