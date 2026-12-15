"""Counts and page numbers on an admin list cover only the rows the caller may
view, also when that is decided by ``can`` and not by ``queryset``."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.admin import modeladmin as modeladmin_module
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, field, use_database
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open


class Doc(Model, table="alc_docs"):
    id: int = field(primary_key=True)
    title: str
    secret: bool


class DocAdmin(ModelAdmin[Doc]):
    slug = "docs"
    columns = ("title",)
    ordering = ("id",)
    per_page = 2
    show_count = True

    def can(self, principal: Caller[Any], action: str, row: Doc | None = None) -> bool:
        return row is None or not row.secret


class PlainDocAdmin(DocAdmin):
    can = ModelAdmin.can


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'counts.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE alc_docs (id integer PRIMARY KEY, title text NOT NULL, "
        "secret boolean NOT NULL)"
    )
    try:
        with use_database(opened):
            for key in range(1, 8):  # 1, 3, 5, 7 are open; 2, 4, 6 are hidden
                await Doc.acreate(id=key, title=f"doc-{key}", secret=key % 2 == 0)
            yield url
    finally:
        opened.close()


def application(url: str, entry: type[DocAdmin] = DocAdmin) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Doc, entry, slug="docs")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def page(app: Hinoki, query: str = "") -> str:
    async with ASGIClient(app) as client:
        reply = await client.get("/admin/docs", query=query)
    assert reply.status == 200, reply.raw
    return reply.raw.decode()


def shown(html: str) -> list[str]:
    body = html.split("<tbody", 1)[1].split("</tbody>", 1)[0]
    return list(dict.fromkeys(re.findall(r"doc-\d", body)))


async def test_the_total_and_the_pages_leave_out_rows_the_caller_may_not_view(
    database: str,
) -> None:
    first = await page(application(database))
    second = await page(application(database), "page=2")
    beyond = await page(application(database), "page=3")

    assert shown(first) == ["doc-1", "doc-3"]
    assert shown(second) == ["doc-5", "doc-7"]
    assert "1\u20132 of 4" in first and "3\u20134 of 4" in second
    assert "page=3" not in first and "page=2" in first
    assert shown(beyond) == [] and "of 4" in beyond
    for html in (first, second, beyond):
        assert "of 7" not in html and "of 5" not in html


async def test_a_page_never_shows_fewer_visible_rows_than_the_total_promises(
    database: str,
) -> None:
    html = await page(application(database), "page=2")

    assert len(shown(html)) == 2  # not 1: the hidden rows are skipped before paging


async def test_the_navigation_count_is_taken_from_the_visible_rows(
    database: str,
) -> None:
    html = await page(application(database))

    nav = html.split("<nav", 1)[1].split("</nav>", 1)[0]
    assert ">4<" in nav and ">7<" not in nav


async def test_a_model_without_a_row_check_counts_in_sql(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(modeladmin_module, "ROW_SCAN_LIMIT", 1)

    html = await page(application(database, PlainDocAdmin))

    assert "1\u20132 of 7" in html


async def test_a_scan_longer_than_its_limit_counts_only_what_it_read(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(modeladmin_module, "ROW_SCAN_LIMIT", 3)

    html = await page(application(database))

    assert shown(html) == ["doc-1", "doc-3"]
    assert "of 2" in html  # rows 1 to 3 read, row 2 hidden: two are visible
