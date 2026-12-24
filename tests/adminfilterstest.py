"""Declared admin list filters: typed values, allowed operators, relation paths,
the caller's scope kept under every filter, and bounded input."""

from __future__ import annotations

import enum
import re
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, Filter, ModelAdmin, listfilters
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.jsonvalue import JsonValue
from hinoki.orm import (
    Model,
    OnDelete,
    QuerySet,
    current_database,
    field,
    foreign_key,
    use_database,
)
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open


class Level(enum.Enum):
    JUNIOR = "junior"
    SENIOR = "senior"


class Team(Model, table="alf_teams"):
    id: int = field(primary_key=True)
    name: str
    tenant: str


class Member(Model, table="alf_members"):
    id: int = field(primary_key=True)
    name: str
    age: int
    active: bool
    joined: date
    level: Level
    tenant: str
    note: str | None = None
    team_id: int | None = foreign_key(
        Team, on_delete=OnDelete.SET_NULL, default=None, related_name="members"
    )


class TeamAdmin(ModelAdmin[Team]):
    slug = "teams"
    columns = ("name",)

    def queryset(self, principal: Caller[Any]) -> QuerySet[Team]:
        return Team.filter(tenant="ours")

    def can(self, principal: Caller[Any], action: str, row: Team | None = None) -> bool:
        return row is None or row.name != "Locked Team"


class ClosedTeamAdmin(TeamAdmin):
    def can(self, principal: Caller[Any], action: str, row: Team | None = None) -> bool:
        return False


class MemberAdmin(ModelAdmin[Member]):
    slug = "members"
    columns = ("name", "age", "team__name")
    ordering = ("id",)
    per_page = 2
    filters: ClassVar[tuple[Filter | str, ...]] = (
        "age",
        Filter("name", ops=("contains",)),
        Filter("active"),
        Filter("joined", ops=("gte", "lte")),
        Filter("level", ops=("eq", "in")),
        Filter("note", ops=("eq", "isnull")),
        Filter("team__name", ops=("eq", "contains"), label="Team"),
    )

    def queryset(self, principal: Caller[Any]) -> QuerySet[Member]:
        return Member.filter(tenant="ours")


class CheckedMemberAdmin(MemberAdmin):
    def can(
        self, principal: Caller[Any], action: str, row: Member | None = None
    ) -> bool:
        return row is None or row.name != "Hidden Hana"


TEAMS = ((1, "Red", "ours"), (2, "Locked Team", "ours"), (3, "Foreign Team", "theirs"))
MEMBERS = (
    # id, name, age, active, joined, level, tenant, note, team
    (1, "Ada", 30, True, "2024-01-10", "senior", "ours", None, 1),
    (2, "Bo", 25, True, "2024-02-10", "junior", "ours", "x", 1),
    (3, "Cy", 41, False, "2024-03-10", "senior", "ours", None, 2),
    (4, "Di", 52, True, "2024-04-10", "junior", "ours", "y", 3),
    (5, "Hidden Hana", 33, True, "2024-05-10", "senior", "ours", None, None),
    (6, "Eve", 29, True, "2024-06-10", "junior", "theirs", None, 1),
    (7, "Fay", 36, True, "2024-07-10", "senior", "ours", None, None),
    (8, "Gus", 38, True, "2024-08-10", "senior", "ours", None, None),
)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'filters.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE alf_teams (id integer PRIMARY KEY, name text NOT NULL, "
        "tenant text NOT NULL)"
    )
    await opened.aexecute(
        "CREATE TABLE alf_members (id integer PRIMARY KEY, name text NOT NULL, "
        "age integer NOT NULL, active boolean NOT NULL, joined date NOT NULL, "
        "level text NOT NULL, tenant text NOT NULL, note text, team_id integer)"
    )
    try:
        with use_database(opened):
            for key, name, tenant in TEAMS:
                await Team.acreate(id=key, name=name, tenant=tenant)
            for key, name, age, active, joined, level, tenant, note, team in MEMBERS:
                await Member.acreate(
                    id=key,
                    name=name,
                    age=age,
                    active=active,
                    joined=date.fromisoformat(joined),
                    level=Level(level),
                    tenant=tenant,
                    note=note,
                    team_id=team,
                )
            yield url
    finally:
        opened.close()


def application(
    url: str,
    entry: type[ModelAdmin[Member]] = MemberAdmin,
    teams: type[ModelAdmin[Team]] | None = TeamAdmin,
) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Member, entry, slug="members")
    if teams is not None:
        site.register(Team, teams, slug="teams")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def get(app: Hinoki, **query: str) -> tuple[int, str]:
    async with ASGIClient(app) as client:
        reply = await client.get("/admin/members", query=urlencode(query))
    return reply.status, reply.raw.decode()


def names(html: str) -> list[str]:
    body = html.split("<tbody", 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r"<td[^>]*>\s*(?:<a[^>]*>)?([A-Z][a-z]+(?: [A-Z][a-z]+)?)", body)
    return [cell for cell in cells if cell not in {"Red"}]


def summary(html: str) -> str:
    found = re.search(r"(\d+\u2013\d+ of \d+|0 rows)", html)
    assert found, html
    return found.group(1)


async def listed(url: str, entry: Any = MemberAdmin, **query: str) -> str:
    status, html = await get(application(url, entry), **query)
    assert status == 200, html
    return html


async def test_typed_columns_narrow_the_list(database: str) -> None:
    older = await listed(database, **{"f.age.gte": "35"})
    assert names(older) == ["Cy", "Di"] and summary(older) == "1\u20132 of 4"

    by_text = await listed(database, **{"f.name.contains": "y"})
    assert names(by_text) == ["Cy", "Fay"]

    inactive = await listed(database, **{"f.active.eq": "false"})
    assert names(inactive) == ["Cy"]

    window = await listed(
        database, **{"f.joined.gte": "2024-02-01", "f.joined.lte": "2024-03-31"}
    )
    assert names(window) == ["Bo", "Cy"]

    levels = await listed(database, **{"f.level.in": "JUNIOR,SENIOR", "f.age.eq": "25"})
    assert names(levels) == ["Bo"]

    assert names(await listed(database, **{"f.level.eq": "JUNIOR"})) == ["Bo", "Di"]
    assert names(await listed(database, **{"f.note.isnull": "false"})) == ["Bo", "Di"]


async def test_a_relation_filter_follows_the_related_admins_scope(
    database: str,
) -> None:
    visible = await listed(database, **{"f.team__name.eq": "Red"})
    assert names(visible) == ["Ada", "Bo"]  # Eve is in Red too, but not in this scope

    partial = await listed(database, **{"f.team__name.contains": "e"})
    assert names(partial) == ["Ada", "Bo"]


@pytest.mark.parametrize("name", ["Locked Team", "Foreign Team", "No Such Team"])
async def test_a_filter_cannot_find_rows_through_a_related_row_it_may_not_view(
    database: str, name: str
) -> None:
    html = await listed(database, **{"f.team__name.eq": name})

    assert names(html) == [] and summary(html) == "0 rows"


async def test_a_related_filter_is_refused_when_the_related_admin_hides_the_model(
    database: str,
) -> None:
    app = application(database, MemberAdmin, ClosedTeamAdmin)

    status, html = await get(app, **{"f.team__name.eq": "Red"})

    assert status == 403 and "Red" not in html


async def test_filters_never_leave_the_callers_scope(database: str) -> None:
    everyone = await listed(database, **{"f.active.eq": "true"})
    assert "Eve" not in everyone and summary(everyone) == "1\u20132 of 6"

    foreign = await listed(database, **{"f.name.contains": "Eve"})
    empty = await listed(database, **{"f.name.contains": "Nobody"})
    assert names(foreign) == names(empty) == []
    assert summary(foreign) == summary(empty) == "0 rows"


async def test_filters_and_counts_leave_out_rows_the_row_check_hides(
    database: str,
) -> None:
    every = await listed(database, CheckedMemberAdmin, **{"f.active.eq": "true"})
    assert summary(every) == "1\u20132 of 5"  # Hidden Hana, Eve and Cy are out

    by_name = await listed(database, CheckedMemberAdmin, **{"f.name.contains": "Hana"})
    absent = await listed(database, CheckedMemberAdmin, **{"f.name.contains": "Zed"})
    assert names(by_name) == names(absent) == []
    assert summary(by_name) == summary(absent) == "0 rows"

    third = await listed(
        database, CheckedMemberAdmin, **{"f.active.eq": "true", "page": "3"}
    )
    assert names(third) == ["Gus"] and summary(third) == "5\u20135 of 5"


async def test_pagination_keeps_the_filters_and_counts_the_matches(
    database: str,
) -> None:
    first = await listed(database, **{"f.age.gte": "29"})
    second = await listed(database, **{"f.age.gte": "29", "page": "2"})
    last = await listed(database, **{"f.age.gte": "29", "page": "3"})

    assert [names(p) for p in (first, second, last)] == [
        ["Ada", "Cy"],
        ["Di", "Hidden Hana"],
        ["Fay", "Gus"],
    ]
    assert summary(first) == "1\u20132 of 6"
    assert "f.age.gte=29" in first and "page=2" in first
    assert "f.age.gte=29" in last and "page=2" in last


async def test_the_form_keeps_the_values_and_escapes_them(database: str) -> None:
    attack = '"><script>alert(1)</script>'

    html = await listed(database, **{"f.name.contains": attack, "q": "<b>"})

    assert "<script>alert(1)</script>" not in html
    assert "&quot;&gt;&lt;script&gt;" in html
    assert 'name="f.name.contains"' in html and "Clear filters" in html
    assert 'type="hidden" name="q" value="&lt;b&gt;"' in html


async def test_a_blank_filter_is_ignored(database: str) -> None:
    html = await listed(database, **{"f.age.gte": "", "f.name.contains": ""})

    assert summary(html) == "1\u20132 of 7"


@pytest.mark.parametrize(
    "query",
    [
        {"f.nope.eq": "1"},  # not declared
        {"f.tenant.eq": "theirs"},  # a column, but not declared
        {"f.age.contains": "3"},  # operator not allowed for the filter
        {"f.age.zzz": "3"},  # unknown operator
        {"f.age": "3"},  # no operator
        {"f.age.gte": "old"},  # not a number
        {"f.joined.gte": "yesterday"},
        {"f.active.eq": "maybe"},
        {"f.level.eq": "BOSS"},
        {"f.note.isnull": "perhaps"},
        {"f.level.in": ",".join(["JUNIOR"] * 21)},
        {"f.name.contains": "x" * 201},
        {"f.name.contains": "a\x00b"},
        {"f." + "n" * 200 + ".eq": "1"},
        {"f.team__secret.eq": "1"},
        {"f.team__id__name.eq": "1"},
    ],
)
async def test_an_undeclared_or_invalid_filter_is_a_400_that_does_not_echo_it(
    database: str, query: dict[str, str]
) -> None:
    status, html = await get(application(database), **query)

    assert status == 400
    for value in query.values():
        if len(value) > 3:
            assert value not in html


async def test_too_many_filters_or_a_repeated_one_are_refused(database: str) -> None:
    many = {f"f.age.{op}": "1" for op in ("eq", "gte")}
    many.update({"f.name.contains": "a", "f.active.eq": "true"})
    many.update({"f.joined.gte": "2024-01-01", "f.joined.lte": "2024-12-31"})
    many.update({"f.level.eq": "JUNIOR", "f.note.eq": "x"})
    assert len(many) == 8
    ok, _ = await get(application(database), **many)
    assert ok == 200
    status, _ = await get(application(database), **{**many, "f.note.isnull": "true"})
    assert status == 400

    async with ASGIClient(application(database)) as client:
        repeated = await client.get(
            "/admin/members", query="f.name.contains=a&f.name.contains=b"
        )
    assert repeated.status == 400


@pytest.mark.parametrize(
    ("declared", "text"),
    [
        (("nope",), "is not a column"),
        (("tenant_secret",), "is not a column"),
        ((Filter("age", ops=("contains",)),), "cannot use the operators"),
        ((Filter("name", ops=("isnull",)),), "cannot use the operators"),
        ((Filter("age", ops=()), "age"), "declared twice"),
        ((Filter("team__tenant__x"),), "is not a column"),
        ((1,), "not a Filter or a column name"),
    ],
)
def test_an_unusable_declaration_is_refused_when_it_is_registered(
    declared: tuple[Any, ...], text: str
) -> None:
    class Bad(MemberAdmin):
        filters = declared

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match=text):
        site.register(Member, Bad, slug="members")


def test_an_excluded_column_cannot_be_filtered() -> None:
    class Bad(MemberAdmin):
        exclude = ("note",)
        filters = ("note",)

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="is excluded"):
        site.register(Member, Bad, slug="members")


async def test_a_relation_filter_needs_a_registered_related_admin(
    database: str,
) -> None:
    with pytest.raises(RegistrationError, match="needs a registered Team admin"):
        application(database, MemberAdmin, None)


async def test_a_relation_filter_matching_too_many_visible_rows_is_refused(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listfilters, "RELATED_MATCHES", 0)

    status, html = await get(application(database), **{"f.team__name.eq": "Red"})

    assert status == 400 and "narrow the filter" in html
    hidden, _ = await get(application(database), **{"f.team__name.eq": "Locked Team"})
    assert hidden == 200  # a row the caller may not view is not counted


class ScopedTeamAdmin(ModelAdmin[Team]):
    slug = "teams"
    columns = ("name",)

    def queryset(self, principal: Caller[Any]) -> QuerySet[Team]:
        return Team.filter(tenant="ours")


async def test_a_related_admin_without_a_row_check_matches_in_the_database(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scanned(*args: Any) -> list[Any]:
        raise AssertionError("scanned rows without a row check")

    monkeypatch.setattr(ModelAdmin, "visible_rows", scanned)
    app = application(database, MemberAdmin, ScopedTeamAdmin)
    status, html = await get(app, **{"f.team__name.eq": "Red"})
    assert status == 200 and names(html) == ["Ada", "Bo"]

    monkeypatch.setattr(listfilters, "RELATED_MATCHES", 0)
    status, html = await get(app, **{"f.team__name.eq": "Red"})
    assert status == 400 and "narrow the filter" in html


class Product(Model, table="alf_products"):
    id: int = field(primary_key=True)
    price: Decimal
    meta: JsonValue


class ProductAdmin(ModelAdmin[Product]):
    columns = ("id", "price", "meta")
    filters = ("price",)


async def test_sqlite_offers_only_supported_order_and_filters(database: str) -> None:
    await current_database().aexecute(
        "CREATE TABLE alf_products (id integer PRIMARY KEY, price text, meta text)"
    )
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Product, ProductAdmin, slug="products")
    app = Hinoki(include=[site], modules=[DatabaseModule(database)])
    async with ASGIClient(app) as client:
        page = await client.get("/admin/products")
        html = page.raw.decode()
        assert (
            "sort=id" in html and "sort=price" not in html and "sort=meta" not in html
        )
        assert 'name="f.price.eq"' in html and 'name="f.price.gte"' not in html
        for query in ("sort=price", "sort=meta", "f.price.eq=1.5"):
            assert (await client.get("/admin/products", query=query)).status == 200
        assert (
            await client.get("/admin/products", query="f.price.gte=1")
        ).status == 400
