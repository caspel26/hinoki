"""``ModelAdmin.inlines``: child rows saved with their parent, through the child
model's own admin."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, AuditEntry, Inline, ModelAdmin
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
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

FORM = {"content-type": "application/x-www-form-urlencoded"}


class Person(Model, table="ai_people"):
    id: int = field(primary_key=True)
    name: str
    tenant: str


class Team(Model, table="ai_teams"):
    id: int = field(primary_key=True)
    title: str


def new_id() -> str:
    return f"new-{uuid.uuid4().hex}"


class Member(Model, table="ai_members"):
    id: str = field(primary_key=True, default_factory=new_id)
    team_id: int = foreign_key(Team, on_delete=OnDelete.CASCADE, related_name="members")
    person_id: int = foreign_key(
        Person, on_delete=OnDelete.CASCADE, related_name="memberships"
    )
    role: str
    active: bool = True


class PersonAdmin(ModelAdmin[Person]):
    slug = "people"
    columns = ("name",)

    def queryset(self, principal: Caller[Any]) -> QuerySet[Person]:
        return Person.filter(tenant="ours")


class MemberAdmin(ModelAdmin[Member]):
    slug = "members"
    columns = ("role",)
    denied: frozenset[str] = frozenset()

    def queryset(self, principal: Caller[Any]) -> QuerySet[Member]:
        return Member.filter(role__in=["lead", "dev", "ops", "boss"])

    def can(
        self, principal: Caller[Any], action: str, row: Member | None = None
    ) -> bool:
        if action in self.denied:
            return False
        return not (row is not None and row.role == "boss" and action != "view")

    async def check(
        self, values: dict[str, Any], principal: Caller[Any], row: Any = None
    ) -> dict[str, str]:
        if values.get("role") == "ops":
            return {"role": "No more ops."}
        return {}


class TeamAdmin(ModelAdmin[Team]):
    slug = "teams"
    columns = ("title",)
    inlines = (Inline(Member, fields=("person_id", "role", "active")),)


# id, team, person, role
MEMBERS = ((1, 1, 1, "lead"), (2, 1, 2, "boss"), (3, 2, 1, "dev"), (4, 1, 1, "hidden"))


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'inlines.sqlite3'}"
    opened = await Database.connect(url)
    for statement in (
        "CREATE TABLE ai_people (id integer PRIMARY KEY, name text NOT NULL, "
        "tenant text NOT NULL)",
        "CREATE TABLE ai_teams (id integer PRIMARY KEY, title text NOT NULL)",
        "CREATE TABLE ai_members (id text PRIMARY KEY, team_id integer NOT NULL, "
        "person_id integer NOT NULL, role text NOT NULL, active boolean NOT NULL)",
    ):
        await opened.aexecute(statement)
    try:
        with use_database(opened):
            await Person.acreate(id=1, name="Ada", tenant="ours")
            await Person.acreate(id=2, name="Bob", tenant="ours")
            await Person.acreate(id=3, name="Eve", tenant="theirs")
            await Team.acreate(id=1, title="Core")
            await Team.acreate(id=2, title="Other")
            for key, team, person, role in MEMBERS:
                await Member.acreate(
                    id=str(key), team_id=team, person_id=person, role=role
                )
            yield url
    finally:
        opened.close()


def application(
    url: str, child: type[ModelAdmin[Member]] | None = MemberAdmin
) -> Hinoki:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Team, TeamAdmin, slug="teams")
    site.register(Person, PersonAdmin, slug="people")
    if child is not None:
        site.register(Member, child, slug="members")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def page(app: Hinoki, path: str = "/admin/teams/1") -> str:
    async with ASGIClient(app) as client:
        reply = await client.get(path)
    assert reply.status == 200, reply.raw
    return reply.raw.decode()


async def post(app: Hinoki, data: dict[str, str], path: str = "/admin/teams/1") -> Any:
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/teams/1")
        csrf = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
        assert csrf is not None
        return await client.post(
            path,
            body=urlencode({"title": "Core", **data, "csrf": csrf[1]}).encode(),
            headers={**FORM, "cookie": f"hinoki_csrf={csrf[1]}"},
        )


def sent(index: int, **values: str) -> dict[str, str]:
    return {f"inline0-{index}-{name}": value for name, value in values.items()}


LEAD = sent(0, key="1", person_id="1", role="lead", active="on")


async def members() -> list[tuple[Any, ...]]:
    """The stored rows, existing ones first; a created row's key reads "new"."""
    found = [
        (
            m.id[:3] if m.id.startswith("new") else m.id,
            m.team_id,
            m.person_id,
            m.role,
            bool(m.active),
        )
        for m in await Member.all()
    ]
    return sorted(found)


BEFORE = [
    ("1", 1, 1, "lead", True),
    ("2", 1, 2, "boss", True),
    ("3", 2, 1, "dev", True),
    ("4", 1, 1, "hidden", True),
]


async def test_the_page_shows_only_this_parents_rows_in_scope(database: str) -> None:
    html = await page(application(database))

    assert 'name="inline0-0-key" value="1"' in html
    assert 'name="inline0-1-key" value="2"' in html
    assert 'value="3"' not in re.findall(r'<input type="hidden"[^>]*-key"[^>]*>', html)
    assert "hidden" not in re.findall(r'name="inline0-\d-role"[^>]*value="(\w*)"', html)
    assert "team_id" not in html
    assert "Eve" not in html  # the person select follows the person admin
    assert 'name="inline0-0-delete"' in html
    assert 'name="inline0-1-delete"' not in html  # the boss cannot be deleted
    assert 'name="inline0-2-role"' in html  # an empty row to add one


async def test_changing_adding_and_deleting_rows(database: str) -> None:
    data = {
        **sent(0, key="1", person_id="2", role="dev"),
        **sent(2, person_id="1", role="lead", active="on"),
        **sent(3, person_id="", role="", active="on"),  # left empty
    }

    reply = await post(application(database), data)

    assert reply.status == 303, reply.raw
    assert await members() == [
        ("1", 1, 2, "dev", False),
        *BEFORE[1:],
        ("new", 1, 1, "lead", True),
    ]

    reply = await post(application(database), sent(0, key="1", delete="on"))

    assert reply.status == 303, reply.raw
    assert [m[0] for m in await members()] == ["2", "3", "4", "new"]


async def test_an_untouched_form_changes_nothing(database: str) -> None:
    data = {**LEAD, **sent(2, person_id="", role="", active="on")}

    reply = await post(application(database), data)

    assert reply.status == 303, reply.raw
    assert await members() == BEFORE


@pytest.mark.parametrize("key", ["3", "4", "99", "x", ""])
@pytest.mark.parametrize("delete", [False, True])
async def test_a_key_that_is_not_this_parents_row_is_refused(
    database: str, key: str, delete: bool
) -> None:
    data = sent(0, key=key, person_id="2", role="dev")
    if delete:
        data.update(sent(0, delete="on"))

    reply = await post(application(database), data)

    assert reply.status == 422
    assert "no longer available" in reply.raw.decode()
    assert await members() == BEFORE


async def test_the_same_row_twice_is_refused(database: str) -> None:
    data = {**LEAD, **sent(1, key="1", person_id="2", role="dev")}

    assert (await post(application(database), data)).status == 422
    assert await members() == BEFORE


async def test_a_posted_parent_key_is_ignored(database: str) -> None:
    data = {
        **sent(0, key="1", person_id="1", role="dev", active="on", team_id="2"),
        **sent(2, person_id="2", role="lead", team_id="2"),
    }

    reply = await post(application(database), data)

    assert reply.status == 303, reply.raw
    assert [m[1] for m in await members()] == [1, 1, 2, 1, 1]


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (sent(2, person_id="3", role="dev"), "not available"),
        (sent(2, person_id="1", role=""), "required"),
        (sent(2, person_id="1", role="ops"), "No more ops."),
        (sent(1, key="2", delete="on"), "may not"),
    ],
)
async def test_one_bad_row_leaves_the_parent_unchanged(
    database: str, row: dict[str, str], message: str
) -> None:
    data = {"title": "Renamed", **sent(0, key="1", person_id="2", role="dev"), **row}

    reply = await post(application(database), data)

    assert reply.status == 422
    assert message in reply.raw.decode()
    assert await members() == BEFORE
    assert (await Team.aget(id=1)).title == "Core"


async def test_a_row_the_save_refuses_rolls_the_parent_back(database: str) -> None:
    # "intern" passes the form and then falls outside the child's queryset
    data = {"title": "Renamed", **sent(2, person_id="1", role="intern")}

    reply = await post(application(database), data)

    assert reply.status != 303
    assert await members() == BEFORE
    assert (await Team.aget(id=1)).title == "Core"


async def test_a_row_the_caller_cannot_change_stays_as_it_is(database: str) -> None:
    data = sent(1, key="2", person_id="1", role="dev")

    reply = await post(application(database), data)

    assert reply.status == 303, reply.raw
    assert await members() == BEFORE


class NoAdding(MemberAdmin):
    denied = frozenset({"add"})


class NoViewing(MemberAdmin):
    denied = frozenset({"view"})


async def test_without_add_no_new_row_is_offered_or_accepted(database: str) -> None:
    app = application(database, NoAdding)

    assert 'name="inline0-2-role"' not in await page(app)
    reply = await post(app, sent(2, person_id="1", role="dev"))

    assert reply.status == 422
    assert await members() == BEFORE


@pytest.mark.parametrize("child", [NoViewing, None])
async def test_without_view_of_the_child_model_there_is_no_inline(
    database: str, child: type[ModelAdmin[Member]] | None
) -> None:
    app = application(database, child)

    assert "inline0-" not in await page(app)
    assert (await post(app, LEAD)).status == 422
    assert (await post(app, {})).status == 303
    assert await members() == BEFORE


async def test_rows_past_the_limit_are_never_read(database: str) -> None:
    reply = await post(application(database), sent(50, person_id="1", role="dev"))

    assert reply.status == 303, reply.raw
    assert await members() == BEFORE


async def test_only_the_first_fifty_rows_are_shown(database: str) -> None:
    for key in range(10, 70):
        await Member.acreate(id=str(key), team_id=1, person_id=1, role="dev")

    html = await page(application(database))

    assert len(re.findall(r'name="inline0-\d+-key"', html)) == 50
    assert "Only the first 50" in html
    assert 'name="inline0-50-role"' not in html


async def test_a_new_parent_saves_its_rows(database: str) -> None:
    app = application(database)
    assert 'name="inline0-0-role"' in await page(app, "/admin/teams/add")
    data = {"id": "7", "title": "New", **sent(0, person_id="2", role="dev")}

    reply = await post(app, data, "/admin/teams/add")

    assert reply.status == 303, reply.raw
    assert (await members())[-1] == ("new", 7, 2, "dev", False)


async def test_a_new_parent_cannot_adopt_an_existing_row(database: str) -> None:
    data = {"id": "7", "title": "New", **LEAD}

    reply = await post(application(database), data, "/admin/teams/add")

    assert reply.status == 422
    assert await members() == BEFORE
    assert await Team.filter(id=7).aexists() is False


async def test_a_refused_form_keeps_what_was_typed(database: str) -> None:
    data = {**LEAD, **sent(2, person_id="2", role="ops")}

    html = (await post(application(database), data)).raw.decode()

    assert re.search(r'name="inline0-2-role"[^>]*>\s*ops</textarea>', html)


class Review(Model, table="ai_reviews"):
    id: str = field(primary_key=True, default_factory=new_id)
    author_id: int = foreign_key(
        Person, on_delete=OnDelete.CASCADE, related_name="written"
    )
    subject_id: int = foreign_key(
        Person, on_delete=OnDelete.CASCADE, related_name="received"
    )
    body: str


@pytest.mark.parametrize(
    ("parent", "inline"),
    [
        (Team, Inline(Review, fields=("body",))),  # no key to the parent
        (Person, Inline(Review, fields=("body",))),  # two keys: fk= is needed
        (Person, Inline(Review, fields=("body",), fk="body")),
        (Person, Inline(Review, fields=(), fk="author_id")),
        (Person, Inline(Review, fields=("author_id",), fk="author_id")),
        (Person, Inline(Review, fields=("id",), fk="author_id")),
        (Person, Inline(Review, fields=("missing",), fk="author_id")),
    ],
)
def test_an_inline_that_cannot_work_is_refused(
    parent: type[Model], inline: Inline
) -> None:
    admin_class = type("Bad", (ModelAdmin,), {"model": parent, "inlines": (inline,)})
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match="inlines"):
        site.register(parent, admin_class)


class Shift(Model, table="ai_shifts"):
    id: str = field(primary_key=True, default_factory=new_id)
    team_id: int = foreign_key(Team, on_delete=OnDelete.CASCADE, related_name="shifts")
    label: str
    data: dict[str, int] = field(default_factory=dict)


class ShiftAdmin(ModelAdmin[Shift]):
    slug = "shifts"
    columns = ("label",)
    json_fields = ("data",)
    seen: ClassVar[list[dict[str, Any]]] = []

    async def check(
        self, values: dict[str, Any], principal: Caller[Any], row: Any = None
    ) -> dict[str, str]:
        self.seen.append(dict(values))
        if values.get("label") == "night" and values.get("team_id") == 7:
            return {"label": "Team 7 has no night shift."}
        return {}


def another_team(_principal: Caller[Any]) -> int:
    return 2


class AssigningShiftAdmin(ShiftAdmin):
    assign: ClassVar = {"team_id": another_team}


class ShiftTeamAdmin(ModelAdmin[Team]):
    slug = "teams"
    columns = ("title",)
    inlines = (Inline(Shift, fields=("label", "data")),)


async def shifts(url: str, child: type[ModelAdmin[Shift]] = ShiftAdmin) -> Hinoki:
    await current_database().aexecute(
        "CREATE TABLE ai_shifts (id text PRIMARY KEY, team_id integer NOT NULL, "
        "label text NOT NULL, data text NOT NULL)"
    )
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Team, ShiftTeamAdmin, slug="teams")
    site.register(Shift, child, slug="shifts")
    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def test_an_untouched_json_row_is_ignored(database: str) -> None:
    app = await shifts(database)
    html = await page(app)
    shown = re.findall(r'name="inline0-\d-data"[^>]*>\n(.*?)</textarea>', html)

    assert shown == ["", "", ""]
    reply = await post(app, sent(0, label="", data=""))
    assert reply.status == 303, reply.raw
    assert await Shift.all().acount() == 0


async def test_check_sees_the_parent_key_of_a_new_parent(database: str) -> None:
    app = await shifts(database)
    data = {"id": "7", "title": "New", **sent(0, label="night", data="")}

    reply = await post(app, data, "/admin/teams/add")

    assert reply.status == 422
    assert "Team 7 has no night shift." in reply.raw.decode()
    assert ShiftAdmin.seen[-1]["team_id"] == 7
    assert await Team.filter(id=7).aexists() is False


async def test_assign_cannot_move_a_row_to_another_parent(database: str) -> None:
    app = await shifts(database, AssigningShiftAdmin)

    reply = await post(app, {"title": "Renamed", **sent(0, label="day", data="")})

    assert reply.status == 422
    assert await Shift.all().acount() == 0
    assert (await Team.aget(id=1)).title == "Core"


class Vanishing(MemberAdmin):
    async def save(
        self, values: dict[str, Any], principal: Caller[Any], row: Any = None
    ) -> Member:
        raise Member.NotFound("gone")


async def test_a_row_that_vanishes_while_saving_keeps_the_form(database: str) -> None:
    data = {"title": "Renamed", **sent(0, key="1", person_id="2", role="dev")}

    reply = await post(application(database, Vanishing), data)

    assert reply.status == 422
    assert "<form" in reply.raw.decode()
    assert await members() == BEFORE
    assert (await Team.aget(id=1)).title == "Core"


async def test_readonly_inline_shows_bounded_rows_without_editing(
    database: str,
) -> None:
    for key in range(10, 14):
        await Member.acreate(id=str(key), team_id=1, person_id=1, role="dev")

    class ReadonlyTeamAdmin(ModelAdmin[Team]):
        slug = "teams"
        columns = ("title",)
        inlines = (
            Inline(Member, fields=("person_id", "role"), readonly=True, limit=2),
        )

    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Team, ReadonlyTeamAdmin, slug="teams")
    site.register(Person, PersonAdmin, slug="people")
    site.register(Member, MemberAdmin, slug="members")
    app = Hinoki(include=[site], modules=[DatabaseModule(database)])

    edit_html = await page(app)
    assert "Only the first 2 are shown here." in edit_html
    assert 'name="inline0-0-delete"' not in edit_html
    assert 'name="inline0-0-key"' not in edit_html
    assert 'name="inline0-2-role"' not in edit_html
    assert 'name="inline0-0-role" disabled' in edit_html

    add_html = await page(app, "/admin/teams/add")
    assert "inline0-" not in add_html

    before = await members()
    # Submitting edited parent succeeds without mutating readonly inline rows
    saved = await post(app, {"title": "Renamed"})
    assert saved.status == 303, saved.raw
    assert await members() == before

    # Forged inline POST fields for a readonly inline are refused
    forged = await post(app, {"title": "Renamed", **LEAD})
    assert forged.status == 422
    assert await members() == before


def test_inline_limit_must_be_in_range() -> None:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    for bad in (0, -1, 51):
        bad_admin = type(
            "BadLimit",
            (ModelAdmin,),
            {
                "model": Team,
                "inlines": (Inline(Member, fields=("role",), limit=bad),),
            },
        )
        with pytest.raises(RegistrationError, match="inlines"):
            site.register(Team, bad_admin)


async def test_audit_each_inline_write_under_the_registered_child_slug(
    database: str,
) -> None:
    class Limited(TeamAdmin):
        inlines = (Inline(Member, fields=("person_id", "role", "active"), limit=2),)

    entries: list[AuditEntry] = []

    async def audit(entry: AuditEntry) -> None:
        entries.append(entry)

    site = Admin(
        access=Access(auth=Open(), permissions=[]),
        secret=SECRET,
        audit=audit,
        audit_models=True,
    )
    site.register(Team, Limited, slug="teams")
    site.register(Person, PersonAdmin, slug="people")
    site.register(Member, MemberAdmin, slug="staff")
    app = Hinoki(include=[site], modules=[DatabaseModule(database)])
    data = {
        **sent(0, key="1", person_id="1", role="dev", active="on"),
        **sent(1, person_id="1", role="dev"),
    }
    assert (await post(app, data)).status == 303
    assert (await post(app, sent(0, key="1", delete="on"))).status == 303
    staff = [e for e in entries if e.target_type == "staff"]
    assert [e.action for e in staff] == ["staff.change", "staff.add", "staff.delete"]
    assert staff[0].summary == "role"
    assert staff[0].target_id == staff[2].target_id == "1"
    assert staff[1].target_id.startswith("new")


async def test_custom_inline_limit_on_submit(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        TeamAdmin,
        "inlines",
        (Inline(Member, fields=("person_id", "role", "active"), limit=2),),
    )
    assert (
        await post(application(database), sent(2, person_id="1", role="dev"))
    ).status == 303
    assert await members() == BEFORE
