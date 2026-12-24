"""Foreign key ``autocomplete_fields``: bounded selects above OPTION_LIMIT."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.admin.site import OPTION_LIMIT
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, OnDelete, QuerySet, field, foreign_key, use_database
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

OPEN = Access(auth=Open(), permissions=[])


class Author(Model, table="ac_authors"):
    id: int = field(primary_key=True)
    name: str
    tenant: str


class Book(Model, table="ac_books"):
    id: int = field(primary_key=True)
    title: str
    author_id: int | None = foreign_key(
        Author, on_delete=OnDelete.SET_NULL, default=None, related_name="books"
    )


class NoSearchTag(Model, table="ac_nosearch"):
    id: int = field(primary_key=True)
    code: int


class TaggedItem(Model, table="ac_tagged"):
    id: int = field(primary_key=True)
    label: str
    tag_id: int | None = foreign_key(
        NoSearchTag, on_delete=OnDelete.SET_NULL, default=None, related_name="items"
    )


class AuthorAdmin(ModelAdmin[Author]):
    slug = "authors"
    columns = ("name",)
    search = ("name",)
    ordering = ("id",)

    def queryset(self, principal: Caller[Any]) -> QuerySet[Author]:
        return Author.filter(tenant="ours")


class HiddenAuthorAdmin(AuthorAdmin):
    def can(
        self, principal: Caller[Any], action: str, row: Author | None = None
    ) -> bool:
        return False


class BookAdmin(ModelAdmin[Book]):
    slug = "books"
    columns = ("title", "author_id")
    autocomplete_fields = ("author_id",)


class NoSearchTagAdmin(ModelAdmin[NoSearchTag]):
    slug = "tags"
    columns = ("id", "code")


class TaggedItemAdmin(ModelAdmin[TaggedItem]):
    slug = "tagged"
    autocomplete_fields = ("tag_id",)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'autocomplete.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE ac_authors (id integer PRIMARY KEY, name text NOT NULL, "
        "tenant text NOT NULL)"
    )
    await opened.aexecute(
        "CREATE TABLE ac_books (id integer PRIMARY KEY, title text NOT NULL, "
        "author_id integer)"
    )
    try:
        with use_database(opened):
            # 205 visible rows + 5 outside tenant scope
            for i in range(1, OPTION_LIMIT + 6):
                name = "Special Match" if i == OPTION_LIMIT + 4 else f"Author {i:03d}"
                await Author.acreate(id=i, name=name, tenant="ours")
            for j in range(1, 6):
                await Author.acreate(
                    id=500 + j, name=f"Special Hidden {j}", tenant="theirs"
                )
            # Book 1 points to Author 205 (past the initial 200)
            await Book.acreate(id=1, title="Chosen Book", author_id=OPTION_LIMIT + 5)
            yield url
    finally:
        opened.close()


def build_app(
    url: str, *, author_admin: type[ModelAdmin[Author]] = AuthorAdmin
) -> Hinoki:
    admin = Admin(access=OPEN, secret=SECRET)
    admin.register(Author, author_admin, slug="authors")
    admin.register(Book, BookAdmin, slug="books")
    return Hinoki(include=[admin], modules=[DatabaseModule(url, max_size=2)])


def test_startup_refusals() -> None:
    # Non-FK field
    admin1 = Admin(access=OPEN, secret=SECRET)
    admin1.register(Author, AuthorAdmin, slug="authors")

    class BadNonFK(ModelAdmin[Book]):
        autocomplete_fields = ("title",)

    with pytest.raises(RegistrationError, match="autocomplete_fields"):
        admin1.register(Book, BadNonFK, slug="books")

    # Target model not registered (checked at api() startup)
    admin2 = Admin(access=OPEN, secret=SECRET)
    admin2.register(Book, BookAdmin, slug="books")
    with pytest.raises(RegistrationError, match="autocomplete_fields"):
        admin2.api()

    # Target model has no search fields (checked at api() startup)
    admin3 = Admin(access=OPEN, secret=SECRET)
    admin3.register(NoSearchTag, NoSearchTagAdmin, slug="tags")
    admin3.register(TaggedItem, TaggedItemAdmin, slug="tagged")
    with pytest.raises(RegistrationError, match="autocomplete_fields"):
        admin3.api()


async def test_reversed_registration_order_works(database: str) -> None:
    admin = Admin(access=OPEN, secret=SECRET)
    admin.register(Book, BookAdmin, slug="books")
    admin.register(Author, AuthorAdmin, slug="authors")
    app = Hinoki(include=[admin], modules=[DatabaseModule(database, max_size=2)])
    async with ASGIClient(app) as client:
        res = await client.get("/admin/books/1")
        assert res.status == 200
        assert '<select id="f-author_id" name="author_id"' in res.raw.decode()


async def test_autocomplete_above_option_limit_and_scoped_search(
    database: str,
) -> None:
    app = build_app(database)
    async with ASGIClient(app) as client:
        # Edit form for Book 1: >200 rows -> renders <select> with chosen row + 200
        res = await client.get("/admin/books/1")
        assert res.status == 200
        body = res.raw.decode()
        assert '<select id="f-author_id" name="author_id"' in body
        assert f"Author {OPTION_LIMIT + 5:03d}" in body
        expected_note = (
            f"Showing {OPTION_LIMIT} choices of more; "
            "narrow them with ?q_author_id=text"
        )
        assert expected_note in body
        assert "Special Hidden" not in body

        # Scoped search ?q_author_id=Special narrows to visible matches only
        filtered = await client.get("/admin/books/1", query="q_author_id=Special")
        assert filtered.status == 200
        nul = await client.get("/admin/books/1", query="q_author_id=Spe%00cial")
        assert "Special Match" in nul.raw.decode()
        fbody = filtered.raw.decode()
        assert "Special Match" in fbody
        assert "Special Hidden" not in fbody
        assert "Showing 200 choices of more" not in fbody


async def test_forged_id_outside_scope_refused_by_check_references(
    database: str,
) -> None:
    app = build_app(database)
    async with ASGIClient(app) as client:
        page = await client.get("/admin/books/1")
        token = page.raw.decode().split('name="csrf" value="', 1)[1].split('"', 1)[0]
        res = await client.post(
            "/admin/books/1",
            body=urlencode(
                {
                    "csrf": token,
                    "title": "Chosen Book",
                    "author_id": "501",  # tenant="theirs", outside scope
                }
            ).encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "cookie": f"hinoki_csrf={token}",
            },
        )
        assert res.status == 422
        assert "That choice is not available." in res.raw.decode()


async def test_unviewable_target_stays_readonly(database: str) -> None:
    app = build_app(database, author_admin=HiddenAuthorAdmin)
    async with ASGIClient(app) as client:
        res = await client.get("/admin/books/1")
        assert res.status == 200
        body = res.raw.decode()
        assert '<select id="f-author_id"' not in body
        assert 'name="author_id"' in body
        assert "disabled" in body
