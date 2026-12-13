"""``relation__column`` in a ``ModelAdmin``'s ``columns`` and ``search`` reads the
related row through that model's own admin."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, OnDelete, QuerySet, field, foreign_key, use_database
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open


class Reseller(Model, table="ar_resellers"):
    id: int = field(primary_key=True)
    name: str
    tenant: str
    secret_code: str


class Org(Model, table="ar_orgs"):
    id: int = field(primary_key=True)
    title: str
    reseller_id: int | None = foreign_key(
        Reseller, on_delete=OnDelete.SET_NULL, default=None, related_name="orgs"
    )


class ResellerAdmin(ModelAdmin[Reseller]):
    slug = "resellers"
    columns = ("name",)
    exclude = ("secret_code",)

    def queryset(self, principal: Caller[Any]) -> QuerySet[Reseller]:
        return Reseller.filter(tenant="ours")

    def can(
        self, principal: Caller[Any], action: str, row: Reseller | None = None
    ) -> bool:
        return row is None or row.name != "Locked Co"

    def display_for(self, principal: Caller[Any], row: Reseller, column: str) -> Any:
        if column == "name" and row.name == "Masked Co":
            return "(hidden)"
        return super().display_for(principal, row, column)


class ClosedResellers(ResellerAdmin):
    def can(
        self, principal: Caller[Any], action: str, row: Reseller | None = None
    ) -> bool:
        return False


class OrgAdmin(ModelAdmin[Org]):
    slug = "orgs"
    # the relation comes first: titles must cope with it where it is not loaded
    columns = ("reseller__name", "title", "reseller__secret_code")
    search = ("title", "reseller__name", "reseller__secret_code")
    ordering = ("id",)


ROWS = (
    (1, "Visible Co", "ours"),
    (2, "Foreign Co", "theirs"),
    (3, "Locked Co", "ours"),
    (4, "Masked Co", "ours"),
)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'relations.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE ar_resellers (id integer PRIMARY KEY, name text NOT NULL, "
        "tenant text NOT NULL, secret_code text NOT NULL)"
    )
    await opened.aexecute(
        "CREATE TABLE ar_orgs (id integer PRIMARY KEY, title text NOT NULL, "
        "reseller_id integer)"
    )
    try:
        with use_database(opened):
            for key, name, tenant in ROWS:
                await Reseller.acreate(
                    id=key, name=name, tenant=tenant, secret_code=f"code-{key}"
                )
                await Org.acreate(id=key, title=f"org-{key}", reseller_id=key)
            await Org.acreate(id=5, title="org-5")
            yield url
    finally:
        opened.close()


def application(
    url: str, target: type[ModelAdmin[Reseller]] | None = ResellerAdmin
) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Org, OrgAdmin, slug="orgs")
    if target is not None:  # registered after the model that points at it
        site.register(Reseller, target, slug="resellers")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def page(app: Hinoki, path: str, query: str = "") -> str:
    async with ASGIClient(app) as client:
        reply = await client.get(path, query=query)
    assert reply.status == 200, reply.raw
    return reply.raw.decode()


def listed(html: str) -> set[str]:
    body = html.split("<tbody", 1)[1].split("</tbody>", 1)[0]
    return set(re.findall(r"org-\d", body))


async def test_a_column_shows_only_what_the_related_admin_shows(
    database: str,
) -> None:
    html = await page(application(database), "/admin/orgs")

    assert listed(html) == {"org-1", "org-2", "org-3", "org-4", "org-5"}
    assert "Visible Co" in html and "(hidden)" in html
    for hidden in ("Foreign Co", "Locked Co", "Masked Co", "code-"):
        assert hidden not in html
    assert "Reseller name" in html
    assert "sort=reseller__name" not in html  # ordering would rank hidden names


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Visible", {"org-1"}),
        ("org-2", {"org-2"}),
        ("Foreign", set()),
        ("Locked", set()),
        ("code-", set()),
        ("Co", {"org-1"}),
        ("Masked", set()),  # only the stored name has it; "(hidden)" is shown
        ("visible co", {"org-1"}),
        ("nothing", set()),
    ],
)
async def test_search_never_matches_through_a_row_the_caller_cannot_see(
    database: str, text: str, found: set[str]
) -> None:
    html = await page(application(database), "/admin/orgs", f"q={text}")

    assert listed(html) == found


@pytest.mark.parametrize("target", [ClosedResellers, None])
async def test_without_view_of_the_related_model_the_column_is_empty(
    database: str, target: type[ModelAdmin[Reseller]] | None
) -> None:
    app = application(database, target)
    html = await page(app, "/admin/orgs")
    searched = await page(app, "/admin/orgs", "q=Visible")

    assert "Visible Co" not in html
    assert listed(searched) == set()


async def test_the_dashboard_and_the_global_search_use_the_same_rules(
    database: str,
) -> None:
    dashboard = await page(application(database), "/admin")
    found = await page(application(database), "/admin/search", "q=Visible")
    hidden = await page(application(database), "/admin/search", "q=Foreign")

    assert "Visible Co" in dashboard and "Foreign Co" not in dashboard
    assert "org-1" in found
    assert "org-2" not in hidden


@pytest.mark.parametrize("path", ["/admin/orgs/1", "/admin/orgs/1/delete"])
async def test_a_title_skips_a_relation_that_is_not_loaded(
    database: str, path: str
) -> None:
    assert "org-1" in await page(application(database), path)


@pytest.mark.parametrize(
    ("option", "name"),
    [
        ("columns", "reseller__missing"),
        ("columns", "missing__name"),
        ("columns", "reseller__orgs__title"),
        ("search", "reseller__id"),
        ("ordering", "reseller__missing"),
    ],
)
def test_a_relation_path_that_cannot_work_is_refused(option: str, name: str) -> None:
    admin_class = type("Bad", (ModelAdmin,), {"model": Org, option: (name,)})
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match=option):
        site.register(Org, admin_class)


def test_a_reverse_relation_is_refused() -> None:
    admin_class = type(
        "Bad", (ModelAdmin,), {"model": Reseller, "columns": ("orgs__title",)}
    )
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="columns"):
        site.register(Reseller, admin_class)


def test_a_relation_through_an_excluded_key_is_refused() -> None:
    admin_class = type(
        "Bad",
        (ModelAdmin,),
        {"model": Org, "columns": ("reseller__name",), "exclude": ("reseller_id",)},
    )
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="columns"):
        site.register(Org, admin_class)
