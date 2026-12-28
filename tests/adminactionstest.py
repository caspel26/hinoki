"""Nested admin pages, @site.action, transactional audit, multi-permission checks,
and safe downloads (ASGI and Kiso)."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote, urlencode
from uuid import UUID, uuid4

import pytest

from hinoki import Access, Caller, Field, Hinoki, Schema
from hinoki.admin import (
    ActionButton,
    ActionRequest,
    Admin,
    AuditEntry,
    Download,
    FormError,
    Link,
    ModelAdmin,
    Page,
    PageRequest,
    Redirect,
    Refusal,
    Section,
    Table,
    Text,
    Tone,
    action,
)
from hinoki.admin.csrf import CONFIRM_FIELD as CONFIRMED_FIELD
from hinoki.admin.users import migrations_path
from hinoki.auth import BaseAuth
from hinoki.db import Database, DatabaseModule, Deadlock, UniqueViolation
from hinoki.errors import NotFound, RegistrationError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.orm import Model, field, migrator, use_database
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AdminSettings, AppSettings
from hinoki.testing import ASGIClient
from hinoki.utils import utc_now
from tests.adminusersuitest import (
    FORM,
    OTHER,
    PASSWORD,
    accounts,
    sign_in,
    token_of,
)

SECRET = "s" * 40


# -- synthetic models (independent of any external app) ----------------------


class Team(Model, table="act_teams"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    name: str


class Account(Model, table="act_accounts"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    label: str


class TeamMember(Model, table="act_team_members"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    team_id: UUID
    account_id: UUID
    role: str


class MetricRating(Model, table="act_metric_ratings"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    score: int


class MetricOperation(Model, table="act_metric_operations"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    kind: str


class AdminAuditLog(Model, table="act_audit_logs"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    action: str
    actor: str
    target_type: str
    target_id: str
    summary: str
    occurred_at: datetime
    metadata_json: str


class RemoveReason(Schema):
    reason: Annotated[str, Field(min_length=3, max_length=60)]


class AuditControl:
    fail_next: bool = False
    fail_with_unique: bool = False


AUDIT_CONTROL = AuditControl()


async def record_audit(entry: AuditEntry) -> None:
    if AUDIT_CONTROL.fail_with_unique:
        AUDIT_CONTROL.fail_with_unique = False
        raise UniqueViolation("duplicate audit")
    if AUDIT_CONTROL.fail_next:
        AUDIT_CONTROL.fail_next = False
        raise RuntimeError("audit sink failure")
    await AdminAuditLog.acreate(
        action=entry.action,
        actor=entry.actor,
        target_type=entry.target_type,
        target_id=entry.target_id,
        summary=entry.summary,
        occurred_at=entry.occurred_at,
        metadata_json=json.dumps(dict(entry.metadata), sort_keys=True),
    )


def build_site(*, deny_ratings_can: bool = False) -> Admin:
    site = Admin(users=accounts(), audit=record_audit)

    @site.admin(Team)
    class TeamAdmin(ModelAdmin[Team]):
        slug = "teams"
        columns = ("name",)

        def can(self, principal: Any, action: str, row: Team | None = None) -> bool:
            if row is None:
                return True
            if action == "view":
                return row.name != "Hidden"
            return not (action == "change" and row.name == "Frozen")

    @site.admin(MetricRating)
    class MetricRatingAdmin(ModelAdmin[MetricRating]):
        slug = "metric-ratings"
        columns = ("score",)

        def can(
            self,
            principal: Any,
            action: str,
            row: MetricRating | None = None,
        ) -> bool:
            if deny_ratings_can:
                return False
            return super().can(principal, action, row)

    @site.admin(MetricOperation)
    class MetricOperationAdmin(ModelAdmin[MetricOperation]):
        slug = "metric-operations"
        columns = ("kind",)

    register_support_routes(site)
    register_report_routes(site)
    register_row_routes(site)
    return site


def register_support_routes(site: Admin) -> None:
    _register_team_pages(site)
    _register_team_actions(site)


def _register_team_pages(site: Admin) -> None:
    @site.page(
        "/teams-support",
        title="Team support",
        nav_group="Support",
        icon="users",
        permission="teams:view",
        atomic=False,
    )
    async def team_index(page: PageRequest[None]) -> Page:
        teams = await Team.all().order_by("name").limit(20)
        rows = [
            [team.name, Link("Open", page.admin_url("teams-support", str(team.id)))]
            for team in teams
        ]
        return Page(Section("Teams", Table(("Name", ""), rows)))

    @site.page(
        "/teams-support/{team_id}",
        title="Team detail",
        permission="teams:view",
        atomic=False,
    )
    async def team_detail(page: PageRequest[None], team_id: UUID) -> Page:
        team = await Team.filter(id=team_id).afirst()
        if team is None:
            raise NotFound("Team not found.")
        memberships = await TeamMember.filter(team_id=team.id).limit(50)
        by_id = {
            a.id: a
            for a in await Account.filter(id__in=[m.account_id for m in memberships])
        }
        can_change = page.can("teams:change")
        rows: list[list[Any]] = []
        for member in memberships:
            acc = by_id.get(member.account_id)
            label = acc.label if acc else str(member.account_id)
            ctrl: Any = (
                ActionButton(
                    "Remove",
                    page.admin_url(
                        "teams-support",
                        str(team.id),
                        "members",
                        str(member.account_id),
                        "remove",
                    ),
                    tone=Tone.DANGER,
                )
                if can_change
                else "Read-only"
            )
            rows.append([label, member.role, ctrl])
        return Page(
            Section(
                team.name,
                Table(("Member", "Role", ""), rows, empty="No members."),
            ),
            subtitle="Manage team membership.",
        )


def _register_team_actions(site: Admin) -> None:

    @site.action(
        "/teams-support/{team_id}/members/{account_id}/remove",
        permission="teams:change",
        notices={"removed": "Member removed from team."},
        audit="team.remove-member",
    )
    async def remove_member(
        action: ActionRequest[None], team_id: UUID, account_id: UUID
    ) -> Redirect:
        team = await Team.filter(id=team_id).afirst()
        if team is None:
            raise NotFound("Team not found.")
        membership = await TeamMember.filter(
            team_id=team.id, account_id=account_id
        ).afirst()
        if membership is None:
            raise NotFound("Membership not found for this team.")
        await TeamMember.adelete(id=membership.id)
        action.audit(
            target_type="team",
            target_id=str(team.id),
            summary=f"Removed account {account_id} from {team.name}",
            metadata={"account_id": str(account_id), "role": membership.role},
        )
        if team.name == "Refuse After Delete":
            raise Refusal("Team is locked by policy.")
        dest = action.return_to(action.admin_url("teams-support", str(team.id)))
        return Redirect(to=dest, notice="removed")

    @site.action(
        "/teams-support/{team_id}/forgot-audit",
        permission="teams:change",
        audit="team.forgot-audit",
    )
    async def forgot_audit(action: ActionRequest[None], team_id: UUID) -> Redirect:
        await Team.filter(id=team_id).adelete()
        return Redirect(to=action.admin_url("teams-support"))

    @site.action(
        "/teams-support/{team_id}/members/{account_id}/remove-with-reason",
        permission="teams:change",
        form=RemoveReason,
        notices={"removed": "Member removed with reason."},
        audit="team.remove-member-reason",
    )
    async def remove_member_reason(
        action: ActionRequest[RemoveReason], team_id: UUID, account_id: UUID
    ) -> Redirect:
        assert action.data is not None
        if action.data.reason == "forbidden":
            raise FormError({"reason": "That reason is not allowed."})
        membership = await TeamMember.filter(
            team_id=team_id, account_id=account_id
        ).afirst()
        if membership is None:
            raise NotFound("Membership not found.")
        await TeamMember.adelete(id=membership.id)
        action.audit(
            target_type="team",
            target_id=str(team_id),
            summary=f"Removed {account_id}",
            metadata={"account_id": str(account_id)},
        )
        return Redirect(
            to=action.admin_url("teams-support", str(team_id)),
            notice="removed",
        )

    @site.action(
        "/teams-support/{team_id}/bad-redirect",
        permission="teams:change",
        audit="team.bad-redirect",
    )
    async def bad_redirect(action: ActionRequest[None], team_id: UUID) -> Redirect:
        await Team.filter(id=team_id).adelete()
        action.audit(
            target_type="team",
            target_id=str(team_id),
            summary="Should roll back",
        )
        return Redirect(to="https://evil.example/phish")


button_calls: list[tuple[UUID, int, str]] = []


def register_row_routes(site: Admin) -> None:
    @site.action(
        "/teams-support/{team_id}/rename",
        permission="teams:view",
        notices={"renamed": "Team renamed."},
        audit="team.rename",
    )
    async def rename_team(action: ActionRequest[None], team_id: UUID) -> Redirect:
        await Account.acreate(label="written before the lookup")
        team = await action.row(Team, team_id, "change")
        await Team.filter(id=team.id).aupdate({"name": "Renamed"}, returning=False)
        action.audit(target_type="team", target_id=str(team.id), summary="Renamed")
        return Redirect(to=action.admin_url("teams-support"), notice="renamed")

    @site.action("/teams-support/{team_id}/rename-named", permission="teams:view")
    async def rename_named(action: ActionRequest[None], team_id: UUID) -> Redirect:
        wanted = action.request.POST.get("only", "")
        team = await action.row(
            Team,
            team_id,
            "change",
            narrow=lambda teams: teams.filter(name=wanted).for_update(),
        )
        await Team.filter(id=team.id).aupdate({"name": "Renamed"}, returning=False)
        return Redirect(to=action.admin_url("teams-support"))

    _register_button_routes(site)


def _register_button_routes(site: Admin) -> None:
    @site.action(
        "/buttons/{team_id}/slots/{slot}/{tag}",
        permission="teams:change",
        notices={"pressed": "Pressed."},
    )
    async def press(
        action: ActionRequest[None], team_id: UUID, slot: int, tag: str
    ) -> Redirect:
        button_calls.append((team_id, slot, tag))
        dest = action.return_to(action.admin_url("teams-support"))
        return Redirect(to=dest, notice="pressed")

    async def twice(action: ActionRequest[None]) -> Redirect:
        return Redirect(to=action.admin_url("teams-support"))

    site.action("/buttons/first", permission="teams:change")(twice)
    site.action("/buttons/second", permission="teams:change")(twice)

    async def stray(action: ActionRequest[None]) -> Redirect:
        return Redirect(to=action.admin_url("teams-support"))

    @site.page("/buttons/{team_id}", title="Buttons", permission="teams:view")
    async def buttons(page: PageRequest[None], team_id: UUID) -> Page:
        good: dict[str, Any] = {"team_id": team_id, "slot": 7, "tag": "a b"}
        cases: dict[str, tuple[Any, dict[str, Any]]] = {
            "ok": (press, good),
            "stray": (stray, {}),
            "twice": (twice, {}),
            "missing": (press, {"team_id": team_id, "slot": 7}),
            "unknown": (press, {**good, "extra": 1}),
            "bad-uuid": (press, {**good, "team_id": "nope"}),
            "bad-int": (press, {**good, "slot": "seven"}),
            "huge-int": (press, {**good, "slot": 2**70}),
            "dot": (press, {**good, "tag": ".."}),
            "empty": (press, {**good, "tag": ""}),
        }
        handler, params = cases[page.request.GET.get("case", "ok")]
        return Page(page.button("Press <it>", handler, tone=Tone.ACCENT, **params))


def register_report_routes(site: Admin) -> None:
    @site.page(
        "/reports-summary",
        title="Reports summary",
        nav_group="Reports",
        icon="chart-line",
        permission=("metric-ratings:view", "metric-operations:view"),
        atomic=False,
    )
    async def reports_summary(page: PageRequest[None]) -> Page:
        ratings = await MetricRating.all().acount()
        ops = await MetricOperation.all().acount()
        return Page(
            Section(
                "Summary",
                Table(
                    ("Metric", "Count", ""),
                    [
                        [
                            "Ratings / Operations",
                            f"{ratings} / {ops}",
                            Link(
                                "Export CSV",
                                page.admin_url("reports-summary", "export"),
                            ),
                        ]
                    ],
                ),
            )
        )

    @site.page(
        "/reports-summary/export",
        title="Export reports",
        permission=("metric-ratings:view", "metric-operations:view"),
        atomic=False,
    )
    async def reports_export(page: PageRequest[None]) -> Download:
        ratings = await MetricRating.all().acount()
        ops = await MetricOperation.all().acount()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["metric", "count"])
        writer.writerow(["ratings", ratings])
        writer.writerow(["operations", ops])
        return Download(
            content=buf.getvalue(),
            filename="metrics-report.csv",
            media_type="text/csv; charset=utf-8",
        )


async def _create_test_tables(database: Database) -> None:
    await database.aexecute(
        "CREATE TABLE act_teams (id text PRIMARY KEY, name text NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE act_accounts (id text PRIMARY KEY, label text NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE act_team_members ("
        "id text PRIMARY KEY, team_id text NOT NULL, "
        "account_id text NOT NULL, role text NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE act_metric_ratings (id text PRIMARY KEY, score integer NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE act_metric_operations (id text PRIMARY KEY, kind text NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE act_audit_logs ("
        "id text PRIMARY KEY, action text NOT NULL, actor text NOT NULL, "
        "target_type text NOT NULL, target_id text NOT NULL, "
        "summary text NOT NULL, occurred_at text NOT NULL, "
        "metadata_json text NOT NULL)"
    )


@contextlib.asynccontextmanager
async def open_world(
    url: str, *, deny_ratings_can: bool = False
) -> AsyncIterator[tuple[ASGIClient, Database, Admin]]:
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await _create_test_tables(database)
    site = build_site(deny_ratings_can=deny_ratings_can)
    app = Hinoki(
        settings=AppSettings(
            allowed_hosts=("testserver", "127.0.0.1", "localhost"),
            admin=AdminSettings(secret=Secret(SECRET)),
        ),
        modules=[DatabaseModule(url, max_size=2)],
        include=[site],
    )
    try:
        with use_database(database):
            async with ASGIClient(app, host="127.0.0.1") as client:
                await site.accounts.create_user("root", PASSWORD, superuser=True)
                yield client, database, site
    finally:
        database.close()


@pytest.fixture
async def world(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[tuple[ASGIClient, Database, Admin]]:
    caplog.set_level(logging.ERROR)
    AUDIT_CONTROL.fail_next = False
    AUDIT_CONTROL.fail_with_unique = False
    async with open_world(f"sqlite://{tmp_path / 'actions.sqlite3'}") as opened:
        yield opened


def csrf_from_html(html: str) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', html)
    assert found is not None, html
    return found.group(1)


def extract_cookies(response: Any, jar: dict[str, str]) -> str:
    for name, value in response.header_items:
        if name.lower() == "set-cookie":
            pair = value.split(";", 1)[0]
            if "=" in pair:
                k, v = pair.split("=", 1)
                jar[k.strip()] = v.strip()
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def text(reply: Any) -> str:
    if isinstance(reply.body, str):
        return reply.body
    if isinstance(reply.raw, bytes):
        return reply.raw.decode("utf-8")
    return str(reply.body)


async def submit_form(
    client: ASGIClient,
    path: str,
    data: dict[str, str],
    headers: dict[str, str],
    *,
    csrf_cookie: str = "",
) -> Any:
    cookie = headers["cookie"]
    if csrf_cookie:
        cookie = f"{cookie}; hinoki_csrf={csrf_cookie}"
    return await client.post(
        path,
        body=urlencode(data).encode(),
        headers={**FORM, "cookie": cookie},
    )


async def seed_teams() -> tuple[Team, Team, Account, Account]:
    t1 = await Team.acreate(name="Alpha")
    t2 = await Team.acreate(name="Beta")
    a1 = await Account.acreate(label="alice@example.test")
    a2 = await Account.acreate(label="bob@example.test")
    await TeamMember.acreate(team_id=t1.id, account_id=a1.id, role="admin")
    await TeamMember.acreate(team_id=t2.id, account_id=a2.id, role="member")
    return t1, t2, a1, a2


async def login_with_grants(
    client: ASGIClient, site: Admin, username: str, grants: list[tuple[str, str]]
) -> dict[str, str]:
    user = await site.accounts.create_user(username, OTHER)
    await site.accounts.set_grants(user, set(grants))
    return await sign_in(client, username, OTHER)


# -- Scenario 1: Nested detail + audited POST action -------------------------


async def test_unauthenticated_requests_redirect_to_login(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, _site = world
    t1, _t2, a1, _a2 = await seed_teams()

    get_reply = await client.get(f"/admin/teams-support/{t1.id}")
    post_reply = await client.post(
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove"
    )
    export_reply = await client.get("/admin/reports-summary/export")

    assert (get_reply.status, get_reply.headers["location"]) == (303, "/admin/login")
    assert (post_reply.status, post_reply.headers["location"]) == (303, "/admin/login")
    assert (export_reply.status, export_reply.headers["location"]) == (
        303,
        "/admin/login",
    )


async def test_missing_and_readonly_grants_cannot_mutate(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, _t2, a1, _a2 = await seed_teams()

    no_grant_headers = await login_with_grants(client, site, "nogrant", [])
    assert (
        await client.get(f"/admin/teams-support/{t1.id}", headers=no_grant_headers)
    ).status == 404
    assert (
        await client.post(
            f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
            headers=no_grant_headers,
        )
    ).status == 404

    viewer_headers = await login_with_grants(
        client, site, "viewer", [("teams", "view")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=viewer_headers)
    assert detail.status == 200
    assert "alice@example.test" in text(detail)
    assert "/remove" not in text(detail)  # Remove button hidden for read-only grant

    # Direct POST to the action URL with a valid CSRF token still fails 404!
    csrf = token_of(detail)
    direct_post = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        {"csrf": csrf},
        viewer_headers,
        csrf_cookie=csrf,
    )
    assert direct_post.status == 404
    assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0


async def test_csrf_and_method_checks_on_action(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, _t2, a1, _a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    assert detail.status == 200

    # Missing CSRF -> 403
    missing = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        {},
        headers,
    )
    assert missing.status == 403

    # Bad CSRF -> 403
    bad = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        {"csrf": "invalid-token"},
        headers,
        csrf_cookie="other-token",
    )
    assert bad.status == 403

    # GET on POST-only @site.action -> 405
    get_action = await client.get(
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        headers=headers,
    )
    assert get_action.status == 405
    assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0


async def test_out_of_scope_member_and_bad_uuid_refused_without_audit(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, t2, _a1, a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor2", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    csrf = token_of(detail)

    # a2 belongs to t2, NOT t1!
    cross_team = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a2.id}/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert cross_team.status == 404
    assert await TeamMember.filter(team_id=t2.id, account_id=a2.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0

    # Invalid UUID -> 404
    bad_uuid = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/not-a-uuid/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert bad_uuid.status == 404
    assert await AdminAuditLog.all().acount() == 0


async def test_successful_action_commits_mutation_and_audit_and_shows_notice(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, _t2, a1, _a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor3", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    csrf = token_of(detail)

    reply = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert reply.status == 303
    location = reply.headers["location"]
    assert location.startswith(f"/admin/teams-support/{t1.id}?done=act%3A")

    # Membership deleted, audit persisted
    assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 0
    logs = await AdminAuditLog.all()
    assert len(logs) == 1
    log = logs[0]
    assert log.action == "team.remove-member"
    assert log.actor == "editor3"
    assert log.target_type == "team"
    assert log.target_id == str(t1.id)
    assert str(a1.id) in log.summary
    assert json.loads(log.metadata_json) == {
        "account_id": str(a1.id),
        "role": "admin",
    }

    # Following redirect displays the declared notice
    loc_path, _, loc_query = location.partition("?")
    followed = await client.get(loc_path, query=loc_query, headers=headers)
    assert followed.status == 200
    assert "Member removed from team." in text(followed)


async def test_rollback_leaves_no_mutation_and_no_audit(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    headers = await login_with_grants(
        client, site, "editor4", [("teams", "view"), ("teams", "change")]
    )

    # 1. Refusal after delete + audit -> 409, both rolled back
    t_refuse = await Team.acreate(name="Refuse After Delete")
    acc = await Account.acreate(label="carol@example.test")
    await TeamMember.acreate(team_id=t_refuse.id, account_id=acc.id, role="member")
    detail = await client.get(f"/admin/teams-support/{t_refuse.id}", headers=headers)
    csrf = token_of(detail)
    refused = await submit_form(
        client,
        f"/admin/teams-support/{t_refuse.id}/members/{acc.id}/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert refused.status == 409
    assert "Team is locked by policy." in text(refused)
    assert await TeamMember.filter(team_id=t_refuse.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0

    # 2. Audit sink raises -> 500, deletion rolled back
    t_ok = await Team.acreate(name="Audit Fails")
    await TeamMember.acreate(team_id=t_ok.id, account_id=acc.id, role="member")
    AUDIT_CONTROL.fail_next = True
    sink_err = await submit_form(
        client,
        f"/admin/teams-support/{t_ok.id}/members/{acc.id}/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert sink_err.status == 500
    assert await TeamMember.filter(team_id=t_ok.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0

    # 3. Audit sink raises UniqueViolation -> 500 (NOT 409), deletion rolled back
    t_db = await Team.acreate(name="Audit DB Error")
    await TeamMember.acreate(team_id=t_db.id, account_id=acc.id, role="member")
    AUDIT_CONTROL.fail_with_unique = True
    db_err = await submit_form(
        client,
        f"/admin/teams-support/{t_db.id}/members/{acc.id}/remove",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert db_err.status == 500
    assert await TeamMember.filter(team_id=t_db.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0

    # 4. Audited action does not call action.audit(...) -> 500, deletion rolled back
    t_forgot = await Team.acreate(name="Forget Audit")
    forgot = await submit_form(
        client,
        f"/admin/teams-support/{t_forgot.id}/forgot-audit",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert forgot.status == 500
    assert await Team.filter(id=t_forgot.id).acount() == 1
    assert await AdminAuditLog.all().acount() == 0


async def test_open_redirect_protection_on_return_to_and_redirect_to(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, _t2, a1, _a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor5", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    csrf = token_of(detail)

    # Unsafe return_to falls back to detail page
    for evil in (
        "https://evil.example/phish",
        "//evil.example/phish",
        "/outside-admin",
        "/admin/../outside",
        "/admin/%2e%2e/outside",
        "/admin/.%2e/outside",
        "/admin/\u2603",
        "/admin/a b",
    ):
        t_tmp = await Team.acreate(name="Tmp")
        await TeamMember.acreate(team_id=t_tmp.id, account_id=a1.id, role="member")
        reply = await submit_form(
            client,
            f"/admin/teams-support/{t_tmp.id}/members/{a1.id}/remove",
            {"csrf": csrf, "return_to": evil},
            headers,
            csrf_cookie=csrf,
        )
        assert reply.status == 303
        loc = reply.headers.get("location", "")
        assert loc.startswith(f"/admin/teams-support/{t_tmp.id}?done=")

    # Safe return_to inside /admin is honored
    reply_ok = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove",
        {"csrf": csrf, "return_to": "/admin/teams-support"},
        headers,
        csrf_cookie=csrf,
    )
    assert reply_ok.status == 303
    assert reply_ok.headers.get("location", "").startswith("/admin/teams-support?done=")

    # Handler returning Redirect(to="https://evil.example/phish") -> 500 + rollback
    t_bad = await Team.acreate(name="BadRedirect")
    bad = await submit_form(
        client,
        f"/admin/teams-support/{t_bad.id}/bad-redirect",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )
    assert bad.status == 500
    assert await Team.filter(id=t_bad.id).acount() == 1
    assert await AdminAuditLog.filter(target_id=str(t_bad.id)).acount() == 0


async def test_action_with_form_schema_validates_and_commits(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    t1, _t2, a1, _a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor6", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    csrf = token_of(detail)

    # Schema validation error -> 422
    too_short = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove-with-reason",
        {"csrf": csrf, "reason": "no"},
        headers,
        csrf_cookie=csrf,
    )
    assert too_short.status == 422
    assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 1

    # Handler FormError -> 422
    forbidden = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove-with-reason",
        {"csrf": csrf, "reason": "forbidden"},
        headers,
        csrf_cookie=csrf,
    )
    assert forbidden.status == 422
    assert "That reason is not allowed." in text(forbidden)

    # Valid form -> 303 + deleted + audit
    ok = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/members/{a1.id}/remove-with-reason",
        {"csrf": csrf, "reason": "requested by ticket"},
        headers,
        csrf_cookie=csrf,
    )
    assert ok.status == 303
    assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 0
    assert await AdminAuditLog.filter(action="team.remove-member-reason").acount() == 1


# -- Scenario 2: Multi-permission Analytics + CSV Download -------------------


async def test_multi_permission_analytics_and_csv_download(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    await MetricRating.acreate(score=5)
    await MetricOperation.acreate(kind="sign")

    only_ratings = await login_with_grants(
        client, site, "ratings_only", [("metric-ratings", "view")]
    )
    assert (
        await client.get("/admin/reports-summary", headers=only_ratings)
    ).status == 404
    assert (
        await client.get("/admin/reports-summary/export", headers=only_ratings)
    ).status == 404
    assert "/admin/reports-summary" not in text(
        await client.get("/admin", headers=only_ratings)
    )

    only_ops = await login_with_grants(
        client, site, "ops_only", [("metric-operations", "view")]
    )
    assert (await client.get("/admin/reports-summary", headers=only_ops)).status == 404
    assert (
        await client.get("/admin/reports-summary/export", headers=only_ops)
    ).status == 404

    both = await login_with_grants(
        client,
        site,
        "analyst",
        [("metric-ratings", "view"), ("metric-operations", "view")],
    )
    summary = await client.get("/admin/reports-summary", headers=both)
    assert summary.status == 200
    assert "1 / 1" in text(summary)

    csv_reply = await client.get("/admin/reports-summary/export", headers=both)
    assert csv_reply.status == 200
    assert csv_reply.headers["content-type"] == "text/csv; charset=utf-8"
    assert (
        csv_reply.headers["content-disposition"]
        == 'attachment; filename="metrics-report.csv"'
    )
    assert csv_reply.headers["x-content-type-options"] == "nosniff"
    assert csv_reply.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in csv_reply.headers.get("content-security-policy", "")
    rows = list(csv.reader(io.StringIO(text(csv_reply))))
    assert rows == [["metric", "count"], ["ratings", "1"], ["operations", "1"]]


async def test_model_admin_can_narrowing_blocks_multi_permission_page(
    tmp_path: Path,
) -> None:
    async with open_world(
        f"sqlite://{tmp_path / 'narrow.sqlite3'}", deny_ratings_can=True
    ) as (client, _db, site):
        both = await login_with_grants(
            client,
            site,
            "analyst_blocked",
            [("metric-ratings", "view"), ("metric-operations", "view")],
        )
        assert (await client.get("/admin/reports-summary", headers=both)).status == 404
        assert (
            await client.get("/admin/reports-summary/export", headers=both)
        ).status == 404


# -- Download & AuditEntry safety validation + Registration errors -----------


@pytest.mark.parametrize(
    ("filename", "media_type"),
    [
        ("../secret.csv", "text/csv"),
        ("a/b.csv", "text/csv"),
        ('bad";x.csv', "text/csv"),
        ("bad\r\n.csv", "text/csv"),
        ("page.html", "text/html"),
        ("icon.svg", "image/svg+xml"),
        ("script.js", "application/javascript"),
        ("data.xml", "application/xml"),
        ("ok.csv", "text/csv; filename=evil.html"),
        ("ok.csv", "text/csv; charset=utf-8; charset=utf-7"),
    ],
)
def test_download_rejects_unsafe_filename_or_media_type(
    filename: str, media_type: str
) -> None:
    with pytest.raises(ValueError, match="Download"):
        Download(content="a,b\n", filename=filename, media_type=media_type)


def test_audit_entry_rejects_secrets_and_nested_payloads() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        AuditEntry(
            action="team.update",
            actor="root",
            target_type="team",
            target_id="1",
            summary="ok",
            occurred_at=datetime(2026, 1, 1, 12, 0),
        )
    with pytest.raises(ValueError, match="finite"):
        AuditEntry(
            action="team.update",
            actor="root",
            target_type="team",
            target_id="1",
            summary="ok",
            occurred_at=utc_now(),
            metadata={"score": float("nan")},
        )
    with pytest.raises(TypeError, match="scalar"):
        AuditEntry(
            action="team.update",
            actor="root",
            target_type="team",
            target_id="1",
            summary="ok",
            occurred_at=utc_now(),
            metadata={"token": Secret("raw-secret")},  # type: ignore[dict-item]
        )
    with pytest.raises(TypeError, match="scalar"):
        AuditEntry(
            action="team.update",
            actor="root",
            target_type="team",
            target_id="1",
            summary="ok",
            occurred_at=utc_now(),
            metadata={"raw": {"nested": "dict"}},  # type: ignore[dict-item]
        )


def test_registration_validation_for_nested_pages_and_actions() -> None:
    async def ok_page(page: PageRequest[None], item_id: UUID) -> Page:
        return Page(Text(str(item_id)))

    async def ok_action(action: ActionRequest[None], item_id: UUID) -> Redirect:
        return Redirect(to="/admin")

    async def missing_param(page: PageRequest[None]) -> Page:
        return Page(Text("x"))

    async def bad_param_type(page: PageRequest[None], item_id: datetime) -> Page:
        return Page(Text(str(item_id)))

    # Non-async audit sink
    with pytest.raises(RegistrationError, match="audit sink"):
        Admin(users=accounts(), audit=lambda _e: None)  # type: ignore[arg-type, return-value]

    # Missing param in handler
    site1 = Admin(users=accounts())
    with pytest.raises(RegistrationError, match="accept path parameter"):
        site1.page("/items/{item_id}", title="Item", permission="x:view")(missing_param)

    # Unsupported param type
    with pytest.raises(RegistrationError, match="UUID, int, or str"):
        site1.page("/items/{item_id}", title="Item", permission="x:view")(
            bad_param_type
        )

    # Nested page without permission= on Admin(users=...)
    site2 = Admin(users=accounts())
    site2.register(Team)
    site2.page("/items/{item_id}", title="Item")(ok_page)
    with pytest.raises(RegistrationError, match="must declare permission="):
        site2.api()

    # Action without permission= on Admin(users=...)
    site3 = Admin(users=accounts())
    site3.register(Team)
    site3.action("/items/{item_id}/do")(ok_action)
    with pytest.raises(RegistrationError, match="must declare permission="):
        site3.api()

    # Action with audit= but Admin(audit=None)
    site4 = Admin(users=accounts())
    site4.register(Team)
    site4.action("/items/{item_id}/do", permission="act-teams:change", audit="x")(
        ok_action
    )
    with pytest.raises(RegistrationError, match=r"without Admin\(audit=...\)"):
        site4.api()

    # Audited action with atomic=False
    site5 = Admin(users=accounts(), audit=record_audit)
    with pytest.raises(RegistrationError, match="atomic=True"):
        site5.action(
            "/items/{item_id}/do",
            permission="act-teams:change",
            atomic=False,
            audit="x",
        )(ok_action)

    async def other_action(action: ActionRequest[None], other_id: UUID) -> Redirect:
        return Redirect(to="/admin")

    # Cross-route path parameter conflict rejected at declaration time
    site6 = Admin(users=accounts())
    site6.page("/items/{item_id}", title="Item", permission="x:view")(ok_page)
    with pytest.raises(RegistrationError, match="conflicts with existing parameter"):
        site6.action("/items/{other_id}/do", permission="x:change")(other_action)


class _Bearer(BaseAuth[str]):
    def __init__(self, perms: frozenset[str]) -> None:
        self.perms = perms

    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=self.perms)


async def test_access_mode_enforces_model_slug_permissions(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path / 'access_model_perm.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await _create_test_tables(database)

    def make_app(perms: frozenset[str]) -> Hinoki:
        site = Admin(access=Access(auth=_Bearer(perms), permissions=[]), secret=SECRET)
        site.register(Team, slug="teams")

        @site.page("/team-check", title="Team check", permission="teams:view")
        async def team_check(page: PageRequest[None]) -> Page:
            assert not page.can("teams:bogus")
            return Page(Text("allowed"))

        @site.action("/team-check/do", permission="teams:change")
        async def team_do(action: ActionRequest[None]) -> Redirect:
            return Redirect(to=action.admin_url("team-check"))

        return Hinoki(
            settings=AppSettings(
                allowed_hosts=("127.0.0.1",),
                admin=AdminSettings(secret=Secret(SECRET)),
            ),
            modules=[DatabaseModule(url, max_size=2)],
            include=[site],
        )

    try:
        with use_database(database):
            async with ASGIClient(make_app(frozenset()), host="127.0.0.1") as denied:
                assert (await denied.get("/admin/team-check")).status == 404
                assert (await denied.post("/admin/team-check/do")).status == 404

            async with ASGIClient(
                make_app(frozenset({"teams:view"})), host="127.0.0.1"
            ) as view_only:
                assert (await view_only.get("/admin/team-check")).status == 200
                assert (await view_only.post("/admin/team-check/do")).status == 404
    finally:
        database.close()


# -- action.row: rows read through the registered ModelAdmin ----------------


async def rename(client: ASGIClient, headers: dict[str, str], team_id: object) -> Any:
    shown = await client.get("/admin/teams-support", headers=headers)
    csrf = token_of(shown)
    return await submit_form(
        client,
        f"/admin/teams-support/{team_id}/rename",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )


@pytest.mark.parametrize("name", ["Hidden", "Frozen", None])
async def test_action_row_refuses_a_hidden_row_and_writes_nothing(
    world: tuple[ASGIClient, Database, Admin], name: str | None
) -> None:
    client, _db, site = world
    team_id = (await Team.acreate(name=name)).id if name else uuid4()
    headers = await login_with_grants(
        client, site, "renamer", [("teams", "view"), ("teams", "change")]
    )

    reply = await rename(client, headers, team_id)

    assert reply.status == 404
    assert "Not found." in text(reply)
    assert await Team.filter(name="Renamed").acount() == 0
    assert await Account.all().acount() == 0  # the earlier write was rolled back
    assert await AdminAuditLog.all().acount() == 0


async def test_action_row_with_change_needs_the_change_grant(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    team = await Team.acreate(name="Alpha")
    viewer = await login_with_grants(client, site, "viewer", [("teams", "view")])
    editor = await login_with_grants(
        client, site, "editor", [("teams", "view"), ("teams", "change")]
    )

    refused = await rename(client, viewer, team.id)

    assert refused.status == 404
    assert (await Team.aget(id=team.id)).name == "Alpha"
    assert await AdminAuditLog.all().acount() == 0

    allowed = await rename(client, editor, team.id)

    assert allowed.status == 303
    assert (await Team.aget(id=team.id)).name == "Renamed"
    assert await AdminAuditLog.all().acount() == 1


# -- page.button -------------------------------------------------------------


async def test_button_builds_the_actions_url_and_returns_to_the_page(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    team_id = uuid4()
    headers = await login_with_grants(client, site, "viewer", [("teams", "view")])

    reply = await client.get(f"/admin/buttons/{team_id}", headers=headers)

    assert reply.status == 200
    page = text(reply)
    assert f'action="/admin/buttons/{team_id}/slots/7/a%20b"' in page
    assert f'name="return_to" value="/admin/buttons/{team_id}"' in page
    assert 'name="csrf"' in page
    assert 'class="hn-btn hn-primary" type="submit">Press &lt;it&gt;<' in page


async def test_a_button_post_reaches_the_action_and_redirects_back(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    button_calls.clear()
    team_id = uuid4()
    headers = await login_with_grants(
        client, site, "editor", [("teams", "view"), ("teams", "change")]
    )
    page = text(await client.get(f"/admin/buttons/{team_id}", headers=headers))
    target = re.search(r'action="(/admin/buttons/[^"]+)"', page)
    back = re.search(r'name="return_to" value="([^"]+)"', page)
    assert target is not None and back is not None
    form = re.search(
        r'action="/admin/buttons/[^"]+".*?name="csrf" value="([^"]+)"', page
    )
    assert form is not None

    reply = await submit_form(
        client,
        # A server decodes the path before the application; the test client does not.
        unquote(target.group(1)),
        {"csrf": form.group(1), "return_to": back.group(1)},
        headers,
        csrf_cookie=form.group(1),
    )

    assert reply.status == 303
    assert reply.headers["location"].startswith(f"/admin/buttons/{team_id}?done=")
    assert button_calls == [(team_id, 7, "a b")]


async def test_a_button_does_not_bypass_the_actions_permission(
    world: tuple[ASGIClient, Database, Admin],
) -> None:
    client, _db, site = world
    button_calls.clear()
    team_id = uuid4()
    headers = await login_with_grants(client, site, "viewer", [("teams", "view")])
    page = text(await client.get(f"/admin/buttons/{team_id}", headers=headers))
    csrf = csrf_from_html(page)

    reply = await submit_form(
        client,
        f"/admin/buttons/{team_id}/slots/7/a%20b",
        {"csrf": csrf},
        headers,
        csrf_cookie=csrf,
    )

    assert "Press &lt;it&gt;" in page
    assert reply.status == 404
    assert button_calls == []


@pytest.mark.parametrize(
    ("case", "error", "message"),
    [
        ("stray", "LookupError", "stray is not an @site.action of this admin"),
        ("twice", "LookupError", "twice serves several paths"),
        ("missing", "TypeError", "missing ['tag'], unknown []"),
        ("unknown", "TypeError", "missing [], unknown ['extra']"),
        ("bad-uuid", "TypeError", "team_id='nope' is not a valid UUID"),
        ("bad-int", "TypeError", "slot='seven' is not a valid int"),
        ("huge-int", "TypeError", "is not a valid int"),
        ("dot", "TypeError", "tag='..' is not a valid str"),
        ("empty", "TypeError", "tag='' is not a valid str"),
    ],
)
async def test_a_button_that_cannot_work_is_a_logged_server_error(
    world: tuple[ASGIClient, Database, Admin],
    caplog: pytest.LogCaptureFixture,
    case: str,
    error: str,
    message: str,
) -> None:
    client, _db, site = world
    headers = await login_with_grants(client, site, "viewer", [("teams", "view")])

    reply = await client.get(
        f"/admin/buttons/{uuid4()}", query=f"case={case}", headers=headers
    )

    assert reply.status == 500
    assert error in caplog.text
    assert message in caplog.text


async def test_button_uses_the_mounted_prefix(tmp_path: Path) -> None:
    site = Admin(
        access=Access(auth=_Bearer(frozenset()), permissions=[]),
        secret=SECRET,
        prefix="/back/office",
    )

    @site.action("/touch/{number}")
    async def touch(action: ActionRequest[None], number: int) -> Redirect:
        return Redirect(to=action.admin_url("touch-page"))

    @site.page("/touch-page", title="Touch")
    async def touch_page(page: PageRequest[None]) -> Page:
        return Page(page.button("Touch", touch, number=3))

    app = Hinoki(
        include=[site],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'prefix.sqlite3'}")],
    )
    async with ASGIClient(app) as client:
        reply = await client.get("/back/office/touch-page")

    assert reply.status == 200
    assert 'action="/back/office/touch/3"' in text(reply)
    assert 'name="return_to" value="/back/office/touch-page"' in text(reply)


@pytest.mark.parametrize(("only", "status"), [("Alpha", 303), ("Other", 404)])
async def test_action_row_narrows_and_locks_the_lookup(
    world: tuple[ASGIClient, Database, Admin], only: str, status: int
) -> None:
    client, _db, site = world
    t1, _t2, _a1, _a2 = await seed_teams()
    headers = await login_with_grants(
        client, site, "editor9", [("teams", "view"), ("teams", "change")]
    )
    detail = await client.get(f"/admin/teams-support/{t1.id}", headers=headers)
    csrf = token_of(detail)

    reply = await submit_form(
        client,
        f"/admin/teams-support/{t1.id}/rename-named",
        {"csrf": csrf, "only": only},
        headers,
        csrf_cookie=csrf,
    )

    assert reply.status == status
    expected = "Renamed" if status == 303 else "Alpha"
    assert (await Team.aget(id=t1.id)).name == expected


class NoticeItem(Model, table="act_notice_items"):
    id: int = field(primary_key=True, default=0)
    name: str


async def _post_bulk_archive(
    client: ASGIClient,
    site: Admin,
    actor_headers: dict[str, str],
    ids: list[int],
) -> str:
    list_page = await client.get("/admin/teams", headers=actor_headers)
    csrf = token_of(list_page)
    confirm_page = await client.post(
        "/admin/teams/bulk",
        body=urlencode(
            [("csrf", csrf), ("action", "archive")] + [("ids", str(i)) for i in ids]
        ).encode(),
        headers={
            **actor_headers,
            "content-type": "application/x-www-form-urlencoded",
            "cookie": f"{actor_headers['cookie']}; {site.csrf.cookie}={csrf}",
        },
    )
    assert confirm_page.status == 200
    confirm_body = text(confirm_page)
    marker = f'name="{CONFIRMED_FIELD}" value="'
    start = confirm_body.index(marker) + len(marker)
    end = confirm_body.index('"', start)
    confirmed = confirm_body[start:end]
    confirm_csrf = token_of(confirm_page)
    cookie = f"{actor_headers['cookie']}; {site.csrf.cookie}={confirm_csrf}"
    reply = await client.post(
        "/admin/teams/bulk",
        body=urlencode(
            [
                ("csrf", confirm_csrf),
                ("action", "archive"),
                (CONFIRMED_FIELD, confirmed),
            ]
            + [("ids", str(i)) for i in ids]
        ).encode(),
        headers={
            **actor_headers,
            "content-type": "application/x-www-form-urlencoded",
            "cookie": cookie,
        },
    )
    assert reply.status == 303
    return reply.headers["location"]


async def test_bulk_action_notices_and_permissions(tmp_path: Path) -> None:
    class ItemAdmin(ModelAdmin[NoticeItem]):
        slug = "teams"
        columns = ("name",)

        def can(
            self, principal: Any, action: str, row: NoticeItem | None = None
        ) -> bool:
            if action == "archive":
                return super().can(principal, "change", row)
            return super().can(principal, action, row)

        @action(
            "Archive",
            confirm="Archive selected?",
            notices={
                "archived": "Archived {count} teams.",
                "noop": "Nothing to archive.",
            },
        )
        async def archive(
            self, rows: tuple[NoticeItem, ...], principal: Any
        ) -> str | None:
            mode = rows[0].name
            if mode == "known":
                return "archived"
            if mode == "unknown":
                return "secret free text that must not reach url"
            return None

    class OtherAdmin(ModelAdmin[Account]):
        slug = "accounts"
        columns = ("label",)

    site = Admin(users=accounts(), secret=SECRET)
    site.register(ItemAdmin)
    site.register(OtherAdmin)
    url = f"sqlite://{tmp_path / 'bulk_notices.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await _create_test_tables(database)
    await database.aexecute(
        "CREATE TABLE act_notice_items "
        "(id integer PRIMARY KEY AUTOINCREMENT, name text NOT NULL)"
    )
    app = Hinoki(
        include=[site],
        modules=[DatabaseModule(url, max_size=2)],
    )
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                t_known_1 = await NoticeItem.acreate(id=1, name="known")
                t_known_2 = await NoticeItem.acreate(id=2, name="known")
                t_none = await NoticeItem.acreate(id=3, name="none")
                t_unknown = await NoticeItem.acreate(id=4, name="unknown")

                actor_headers = await login_with_grants(
                    client, site, "actor", [("teams", "view"), ("teams", "change")]
                )
                viewer_headers = await login_with_grants(
                    client, site, "otherviewer", [("accounts", "view")]
                )

                async def follow(location: str) -> Any:
                    path, _, query = location.partition("?")
                    return await client.get(path, query=query, headers=actor_headers)

                # 1. Known code fills {count} and appears in URL as code, not free text
                loc1 = await _post_bulk_archive(
                    client, site, actor_headers, [t_known_1.id, t_known_2.id]
                )
                assert "done=action:teams:archive:archived:2" in unquote(loc1)
                page1 = await follow(loc1)
                assert "Archived 2 teams." in text(page1)

                # 2. None => today's default notice
                loc2 = await _post_bulk_archive(
                    client, site, actor_headers, [t_none.id]
                )
                assert "done=action:teams:archive&" in unquote(loc2) or unquote(
                    loc2
                ).endswith("done=action:teams:archive")
                page2 = await follow(loc2)
                assert "Archive completed." in text(page2)

                # 3. Unknown returned code => never reaches URL, safe default notice
                loc3 = await _post_bulk_archive(
                    client, site, actor_headers, [t_unknown.id]
                )
                assert "secret" not in unquote(loc3)
                page3 = await follow(loc3)
                assert "Archive completed." in text(page3)

                # 4. Tampered unknown code in URL => safe default notice
                tampered = await client.get(
                    "/admin/teams",
                    query="done=action:teams:archive:bogus:2",
                    headers=actor_headers,
                )
                assert "Archive completed." in text(tampered)

                # 5. Caller who cannot view the model sees nothing
                hidden = await client.get(
                    "/admin/accounts",
                    query="done=action:teams:archive:archived:2",
                    headers=viewer_headers,
                )
                assert "Archived 2 teams." not in text(hidden)
                assert "Archive completed." not in text(hidden)
    finally:
        database.close()


def touch_app(tmp_path: Path, **button: Any) -> Hinoki:
    """An admin whose page shows one button built from ``button``."""
    site = Admin(
        access=Access(auth=_Bearer(frozenset()), permissions=[]), secret=SECRET
    )

    @site.action("/touch/{number}")
    async def touch(action: ActionRequest[None], number: int) -> Redirect:
        return Redirect(to=action.admin_url("touch-page"))

    @site.page("/touch-page", title="Touch")
    async def touch_page(page: PageRequest[None]) -> Page:
        params = dict(button)
        return Page(page.button("Touch", params.pop("target"), **params))

    return Hinoki(
        include=[site],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'touch.sqlite3'}")],
    )


@pytest.mark.parametrize(
    ("return_to", "field"),
    [
        (None, 'name="return_to" value="/admin/touch-page"'),
        ("/admin/elsewhere", 'name="return_to" value="/admin/elsewhere"'),
        ("", None),
    ],
)
async def test_a_button_names_its_action_by_path_and_picks_where_to_return(
    tmp_path: Path, return_to: str | None, field: str | None
) -> None:
    app = touch_app(tmp_path, target="/touch/{number}", number=3, return_to=return_to)
    async with ASGIClient(app) as client:
        shown = text(await client.get("/admin/touch-page"))

    assert 'action="/admin/touch/3"' in shown
    if field is None:
        assert 'name="return_to"' not in shown
    else:
        assert field in shown


async def test_a_button_for_an_unknown_path_is_a_lookup_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    async with ASGIClient(touch_app(tmp_path, target="/nowhere")) as client:
        reply = await client.get("/admin/touch-page")

    assert reply.status == 500
    assert "'/nowhere' is not an @site.action of this admin" in caplog.text


# -- Kiso parity test --------------------------------------------------------


async def _kiso_login(
    http_client: HTTPClient, base_url: str, jar: dict[str, str]
) -> str:
    login_get = await http_client.aget(
        f"{base_url}/admin/login", follow_redirects=False
    )
    assert login_get.status == 200
    csrf_login = csrf_from_html(login_get.text)
    cookie_hdr = extract_cookies(login_get, jar)
    login_post = await http_client.apost(
        f"{base_url}/admin/login",
        data=urlencode(
            {"csrf": csrf_login, "username": "kiso_ops", "password": OTHER}
        ).encode(),
        headers={**FORM, "cookie": cookie_hdr},
        follow_redirects=False,
    )
    assert login_post.status == 303
    return extract_cookies(login_post, jar)


async def test_kiso_serves_nested_page_audited_action_and_download(
    tmp_path: Path,
) -> None:
    url = f"sqlite://{tmp_path / 'kiso_actions.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await _create_test_tables(database)

    site = build_site()
    app = Hinoki(
        settings=AppSettings(
            allowed_hosts=("testserver", "127.0.0.1", "localhost"),
            admin=AdminSettings(secret=Secret(SECRET)),
        ),
        modules=[DatabaseModule(url, max_size=2)],
        include=[site],
    )
    with use_database(database):
        await site.accounts.create_user("root", PASSWORD, superuser=True)
        user = await site.accounts.create_user("kiso_ops", OTHER)
        await site.accounts.set_grants(
            user,
            {
                ("teams", "view"),
                ("teams", "change"),
                ("metric-ratings", "view"),
                ("metric-operations", "view"),
            },
        )
        t1 = await Team.acreate(name="Kiso Team")
        a1 = await Account.acreate(label="kiso@example.test")
        await TeamMember.acreate(team_id=t1.id, account_id=a1.id, role="admin")
        await MetricRating.acreate(score=4)
        await MetricOperation.acreate(kind="sign")

    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        async with HTTPClient(allow_private_addresses=True) as http_client:
            jar: dict[str, str] = {}
            auth_cookie = await _kiso_login(http_client, base_url, jar)

            # 1. Nested detail page
            detail = await http_client.aget(
                f"{base_url}/admin/teams-support/{t1.id}",
                headers={"cookie": auth_cookie},
                follow_redirects=False,
            )
            assert detail.status == 200
            assert "kiso@example.test" in detail.text
            csrf = csrf_from_html(detail.text)

            # 2. Nested audited POST action
            action_cookie = extract_cookies(detail, jar)
            act = await http_client.apost(
                f"{base_url}/admin/teams-support/{t1.id}/members/{a1.id}/remove",
                data=urlencode({"csrf": csrf}).encode(),
                headers={**FORM, "cookie": action_cookie},
                follow_redirects=False,
            )
            assert act.status == 303
            assert act.headers.get("location", "").startswith(
                f"/admin/teams-support/{t1.id}?done=act%3A"
            )

            # 3. Missing membership returns 404 over Kiso
            not_found = await http_client.apost(
                f"{base_url}/admin/teams-support/{t1.id}/members/{a1.id}/remove-with-reason",
                data=urlencode({"csrf": csrf, "reason": "test"}).encode(),
                headers={**FORM, "cookie": action_cookie},
                follow_redirects=False,
            )
            assert not_found.status == 404

            # 4. CSV Download over Kiso
            dl = await http_client.aget(
                f"{base_url}/admin/reports-summary/export",
                headers={"cookie": action_cookie},
                follow_redirects=False,
            )
            assert dl.status == 200
            assert dl.headers.get("content-type") == "text/csv; charset=utf-8"
            assert (
                dl.headers.get("content-disposition")
                == 'attachment; filename="metrics-report.csv"'
            )
            assert dl.headers.get("x-content-type-options") == "nosniff"
            assert "ratings,1" in dl.text
    finally:
        await worker.stop()

    with use_database(database):
        assert await TeamMember.filter(team_id=t1.id, account_id=a1.id).acount() == 0
        assert await AdminAuditLog.filter(target_id=str(t1.id)).acount() == 1
    database.close()


async def test_a_deadlock_in_an_action_is_not_shown_as_a_refusal(
    world: tuple[ASGIClient, Database, Admin], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lose(*_args: Any) -> Any:
        raise Deadlock("deadlock")

    client, _db, site = world
    team = await Team.acreate(name="Locked")
    headers = await login_with_grants(
        client, site, "renamer", [("teams", "view"), ("teams", "change")]
    )
    monkeypatch.setattr("hinoki.admin.actions._run_action_once", lose)

    reply = await rename(client, headers, team.id)

    assert reply.status == 500, reply.status
