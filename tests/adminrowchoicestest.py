"""Choices of related rows follow the related admin's ``can(view, row)``, and
integer keys posted by a many-to-many field are saved."""

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.admin.forms import FieldProblem, to_datetime
from hinoki.admin.users.limits import FREE_FAILURES, UserBackoff
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError, TooManyRequests
from hinoki.orm import (
    Model,
    OnDelete,
    field,
    foreign_key,
    many_to_many,
    use_database,
)
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open


class Tag(Model, table="row_tags"):
    id: int = field(primary_key=True)
    name: str


class Entry(Model, table="row_entries"):
    id: int = field(primary_key=True)
    name: str
    main_id: int = foreign_key(Tag, on_delete=OnDelete.CASCADE)
    tags = many_to_many(Tag, ids_name="tags_ids", max_items=5)


class TagAdmin(ModelAdmin[Tag]):
    columns = ("name",)

    def can(self, principal: Caller[Any], action: str, row: Tag | None = None) -> bool:
        return row is None or row.name != "Hidden"


class EntryAdmin(ModelAdmin[Entry]):
    columns = ("name",)


async def schema(url: str) -> Database:
    database = await Database.connect(url)
    bridge = Entry.__bridges__[0]
    columns = ",".join(
        f"{name} {'text primary key' if name == 'id' else 'integer'}"
        for name in bridge.__columns__
    )
    for table in (
        "row_tags(id integer primary key, name text not null)",
        "row_entries(id integer primary key, name text not null,"
        " main_id integer not null)",
        f"{bridge.__table__}({columns}, unique(entry_id, tag_id))",
    ):
        await database.aexecute(f"CREATE TABLE {table}")
    return database


async def test_hidden_rows_are_neither_offered_nor_linked(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path / 'admin.db'}"
    database = await schema(url)
    with use_database(database):
        await Tag.acreate(id=1, name="Seen")
        await Tag.acreate(id=2, name="Hidden")
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Tag, TagAdmin, slug="tags")
    site.register(Entry, EntryAdmin, slug="entries")
    app = Hinoki(include=[site], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        page = (await client.get("/admin/entries/add")).raw.decode()
        assert "Seen" in page and "Hidden" not in page
        token = re.search(r'name="csrf" value="([^"]+)"', page)
        assert token is not None
        headers = {
            "content-type": "application/x-www-form-urlencoded",
            "cookie": f"hinoki_csrf={token[1]}",
        }

        async def post(path: str, ident: int, main: int, tags: int) -> int:
            body = urlencode(
                {
                    "csrf": token[1],
                    "id": ident,
                    "name": "n",
                    "main_id": main,
                    "tags_ids": tags,
                }
            )
            answer = await client.post(path, body=body.encode(), headers=headers)
            return answer.status

        assert await post("/admin/entries/add", 1, 2, 1) == 422
        assert await post("/admin/entries/add", 1, 1, 2) == 422
        assert await post("/admin/entries/add", 1, 1, 1) == 303
        with use_database(database):
            entry = await Entry.aget(id=1)
            await entry.tags.aadd(await Tag.aget(id=2))
        assert await post("/admin/entries/1", 1, 1, 1) == 303
        with use_database(database):
            kept = sorted(tag.id for tag in await entry.tags.query())
        assert kept == [1, 2]


def test_parallel_guesses_count_before_they_are_answered() -> None:
    backoff = UserBackoff()
    running = [backoff.attempt("ada") for _ in range(FREE_FAILURES + 1)]
    for attempt in running:
        attempt.__enter__()
    with pytest.raises(TooManyRequests), backoff.attempt("ada"):
        pass
    for attempt in running:
        attempt.__exit__(None, None, None)
    assert backoff.pending == {}


@pytest.mark.parametrize("value", ["0001-01-01T00:00+05:00", "9999-12-31T23:59-05:00"])
def test_a_date_past_the_range_is_a_field_problem(value: str) -> None:
    with pytest.raises(FieldProblem, match="range"):
        to_datetime(value)


class Person(Model, table="row_people"):
    id: int = field(primary_key=True)
    name: str
    email: str


class Note(Model, table="row_notes"):
    id: int = field(primary_key=True)
    person_id: int = foreign_key(Person, on_delete=OnDelete.CASCADE)


class PersonAdmin(ModelAdmin[Person]):
    columns = ("name", "email")
    masked = ("email",)


def test_a_masked_column_is_not_searched_or_sortable() -> None:
    entry = PersonAdmin()
    entry.validate_config("people")
    assert entry.search == ("name",)


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("search", ("email",)),
        ("filters", ("email",)),
        ("sort_fields", {"email": "email"}),
        ("masked", ("phone",)),
    ],
)
def test_a_masked_column_cannot_be_reachable(option: str, value: object) -> None:
    exposed = type("Exposed", (PersonAdmin,), {option: value})
    with pytest.raises(RegistrationError, match="masked"):
        exposed().validate_config("people")


@pytest.mark.parametrize(
    "options",
    [
        {"filters": ("person__email",)},
        {"search": ("person__email",)},
        {
            "columns": ("person__email",),
            "sort_fields": {"person__email": "person__email"},
        },
    ],
)
def test_a_relation_cannot_reach_a_masked_column(options: dict[str, object]) -> None:
    class NoteAdmin(ModelAdmin[Note]):
        pass

    for name, value in options.items():
        setattr(NoteAdmin, name, value)
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Person, PersonAdmin, slug="people")
    site.register(Note, NoteAdmin, slug="notes")
    with pytest.raises(RegistrationError, match="masked"):
        site.check_autocomplete_fields()
