"""``ModelAdmin.display_for`` decides a cell by caller, and a row's title follows
what ``display`` shows."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field, use_database
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

SHOWN = "alice@example.test"
MASKED = "a***@example.test"


class Contact(Model, table="ad_contacts"):
    id: int = field(primary_key=True)
    email: str


class Masked(ModelAdmin[Contact]):
    slug = "contacts"
    columns = ("email",)
    search = ("email",)

    def display(self, row: Contact, column: str) -> Any:
        return MASKED if column == "email" else super().display(row, column)


class ByCaller(ModelAdmin[Contact]):
    slug = "contacts"
    columns = ("email",)
    search = ("email",)

    def display_for(self, principal: Caller[Any], row: Contact, column: str) -> Any:
        assert principal is not None
        return MASKED if column == "email" else self.display(row, column)


class OwnTitle(ByCaller):
    def title_of(self, row: Contact) -> str:
        return f"Contact number {row.id}"


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[tuple[str, Database]]:
    url = f"sqlite://{tmp_path / 'display.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE ad_contacts (id integer PRIMARY KEY, email text NOT NULL)"
    )
    try:
        with use_database(opened):
            await Contact.acreate(id=1, email=SHOWN)
            yield url, opened
    finally:
        opened.close()


def application(url: str, admin_class: type[ModelAdmin[Contact]]) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Contact, admin_class, slug="contacts")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.mark.parametrize("admin_class", [Masked, ByCaller])
@pytest.mark.parametrize(
    "path",
    ["/admin/contacts", "/admin/contacts/1/delete", "/admin/search?q=alice"],
)
async def test_lists_and_titles_show_only_what_display_shows(
    database: tuple[str, Database],
    admin_class: type[ModelAdmin[Contact]],
    path: str,
) -> None:
    route, _, query = path.partition("?")
    async with ASGIClient(application(database[0], admin_class)) as client:
        reply = await client.get(route, query=query)

    assert reply.status == 200
    assert MASKED in reply.raw.decode()
    assert SHOWN not in reply.raw.decode()


async def test_an_overridden_title_wins(database: tuple[str, Database]) -> None:
    async with ASGIClient(application(database[0], OwnTitle)) as client:
        reply = await client.get("/admin/contacts/1/delete")

    assert "Delete Contact number 1?" in reply.raw.decode()


def test_a_cell_that_is_not_text_leaves_the_raw_value_as_title() -> None:
    class Marked(ModelAdmin[Contact]):
        model = Contact
        columns = ("email",)

        def display(self, row: Contact, column: str) -> Any:
            return object()

    assert Marked().title_of(Contact(id=1, email=SHOWN)) == SHOWN


@pytest.mark.parametrize("hidden", ["", None])
def test_a_hidden_cell_is_not_used_as_title(hidden: str | None) -> None:
    class Hidden(ModelAdmin[Contact]):
        model = Contact
        columns = ("email",)

        def display(self, row: Contact, column: str) -> Any:
            return hidden

    assert Hidden().title_of(Contact(id=1, email=SHOWN)) == "Contact 1"
