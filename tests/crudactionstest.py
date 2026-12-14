"""Two NSS shapes on existing facilities: a domain action that reuses the
resource's lookup and scope through ``scoped_row`` (the service keeps the rule),
and a child resource (membership) whose scope goes through the parent."""

from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import ClassVar
from uuid import UUID

import pytest

from hinoki import Access, Caller, Hinoki, Schema, crud, http
from hinoki.cli.actioninfo import (
    describe_action_detail,
    find_action,
    render_action_text,
)
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.errors import Conflict
from hinoki.orm import (
    Model,
    OnDelete,
    QuerySet,
    field,
    foreign_key,
    soft_delete,
    use_database,
    uuid_pk,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import AuditEvent, AuditMixin, SoftDeleteMixin, TenantMixin
from hinoki.routing import Route
from hinoki.testing import ASGIClient

KEY = JWTKey("k1", "HS256", b"synthetic-test-signing-key-32-bytes")


class Tokens(ClaimsJWTAuth):
    keys: ClassVar[tuple[JWTKey, ...]] = (KEY,)


AUTH = Tokens()
access = Access(auth=AUTH)


def bearer(tenant: str) -> dict[str, str]:
    token = AUTH.issue({"sub": "u", "tenant": tenant}, ttl=300)
    return {"authorization": f"Bearer {token}"}


class Ticket(Model, table="act_tickets"):
    id: UUID = uuid_pk()
    tenant_id: str
    status: str = "open"


class Team(Model, table="act_teams"):
    id: UUID = uuid_pk()
    tenant_id: str
    name: str


class Member(Model, table="act_members"):
    id: UUID = uuid_pk()
    team_id: UUID = foreign_key(Team, on_delete=OnDelete.CASCADE, related_name="rows")
    role: str = field(default="member")


class TicketOut(Schema):
    id: UUID
    status: str


class MemberOut(Schema):
    id: UUID
    team_id: UUID
    role: str


class MemberIn(Schema):
    team_id: UUID
    role: str = "member"


async def close_ticket(ticket: Ticket, rows: QuerySet[Ticket]) -> Ticket:
    """The domain rule, outside the route."""
    if ticket.status == "closed":
        raise Conflict("already closed")
    return await ticket.aupdate_within(rows, status="closed")


@crud(Ticket, path="/tickets", read=TicketOut, access=access)
class Tickets(TenantMixin):
    @http.post("/{item_id}/close", access=access, atomic=True)
    async def close(self, item_id: UUID, caller: Caller[object]) -> TicketOut:
        rows = await self.scoped_rows(caller)
        ticket = await rows.filter(id=item_id).aget()
        closed = await close_ticket(ticket, rows)
        return TicketOut(id=closed.id, status=closed.status)


class TeamTenant(TenantMixin):
    owner_column = "team__tenant_id"


@crud(
    Member,
    path="/members",
    read=MemberOut,
    create=MemberIn,
    delete=True,
    access=access,
)
class Members(TeamTenant): ...


@crud(Ticket, path="/audit-inside", read=TicketOut, delete=True, access=access)
class AuditInside(TenantMixin, AuditMixin):
    async def audit(self, event: AuditEvent) -> None:
        raise RuntimeError("audit store down")


@crud(Ticket, path="/audit-after", read=TicketOut, delete=True, access=access)
class AuditAfter(TenantMixin, AuditMixin):
    async def audit_after_commit(self, event: AuditEvent) -> None:
        raise RuntimeError("notifier down")


class FolderTenant(TenantMixin):
    owner_column = "folder__tenant_id"


T_A, T_B = UUID(int=1), UUID(int=2)
TEAM_A, TEAM_B = UUID(int=11), UUID(int=12)
M_A, M_B = UUID(int=21), UUID(int=22)


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    url = f"sqlite://{tmp_path / 'act.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Ticket, Team, Member):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Ticket.acreate(id=T_A, tenant_id="t-a")
            await Ticket.acreate(id=T_B, tenant_id="t-b")
            await Team.acreate(id=TEAM_A, tenant_id="t-a", name="a")
            await Team.acreate(id=TEAM_B, tenant_id="t-b", name="b")
            await Member.acreate(id=M_A, team_id=TEAM_A)
            await Member.acreate(id=M_B, team_id=TEAM_B)
        app = Hinoki(include=[Tickets, Members], modules=[DatabaseModule(url)])
        async with ASGIClient(app) as c:
            with use_database(database):
                yield c
    finally:
        database.close()


async def test_the_action_closes_inside_the_scope_and_is_atomic(
    client: ASGIClient,
) -> None:
    assert (
        await client.post(f"/tickets/{T_A}/close", headers=bearer("t-a"))
    ).status == 200
    assert (await Ticket.filter(id=T_A).aget()).status == "closed"
    again = await client.post(f"/tickets/{T_A}/close", headers=bearer("t-a"))
    assert again.status == 409


async def test_aupdate_within_narrows_to_instance_pk_with_same_owner_rows(
    client: ASGIClient,
) -> None:
    t_a2 = UUID(int=3)
    await Ticket.acreate(id=t_a2, tenant_id="t-a")
    res = await client.post(f"/tickets/{T_A}/close", headers=bearer("t-a"))
    assert res.status == 200
    assert (await Ticket.filter(id=T_A).aget()).status == "closed"
    assert (await Ticket.filter(id=t_a2).aget()).status == "open"

    # Direct ORM call with multi-row scope updates only the target row.
    row1 = await Ticket.filter(id=T_A).aget()
    row2 = await Ticket.filter(id=t_a2).aget()
    owner_rows = Ticket.filter(tenant_id="t-a")
    await row2.aupdate_within(owner_rows, status="pending")
    assert (await Ticket.filter(id=t_a2).aget()).status == "pending"
    assert (await Ticket.filter(id=T_A).aget()).status == "closed"

    # Out-of-scope update raises NotFound, leaves DB and in-memory field unchanged.
    with pytest.raises(Ticket.NotFound):
        await row1.aupdate_within(Ticket.filter(tenant_id="t-b"), status="hijacked")
    assert row1.status == "closed"
    assert (await Ticket.filter(id=T_A).aget()).status == "closed"
    assert (await Ticket.filter(id=T_B).aget()).status == "open"


async def test_another_tenant_sees_a_404_and_nothing_is_written(
    client: ASGIClient,
) -> None:
    response = await client.post(f"/tickets/{T_B}/close", headers=bearer("t-a"))
    assert response.status == 404
    assert (await Ticket.filter(id=T_B).aget()).status == "open"
    missing = await client.post(f"/tickets/{UUID(int=99)}/close", headers=bearer("t-a"))
    assert missing.status == 404
    assert missing.body | {"request_id": ""} == response.body | {"request_id": ""}


async def test_child_reads_and_deletes_go_through_the_parent(
    client: ASGIClient,
) -> None:
    listed = await client.get("/members", headers=bearer("t-a"))
    assert [item["id"] for item in listed.body["items"]] == [str(M_A)]
    assert (await client.delete(f"/members/{M_B}", headers=bearer("t-a"))).status == 404
    assert await Member.filter(id=M_B).acount() == 1


async def test_a_child_cannot_be_attached_to_another_tenants_parent(
    client: ASGIClient,
) -> None:
    foreign = await client.post(
        "/members", json={"team_id": str(TEAM_B)}, headers=bearer("t-a")
    )
    assert foreign.status == 422
    assert await Member.all().acount() == 2
    own = await client.post(
        "/members",
        json={"team_id": str(TEAM_A), "role": "admin"},
        headers=bearer("t-a"),
    )
    assert own.status == 201
    assert await Member.filter(team_id=TEAM_A).acount() == 2


def find_route(app: Hinoki) -> Route:
    route = find_action(app, "POST:/tickets/{item_id}/close")
    assert route is not None
    return route


async def test_doctor_shows_the_action_and_the_scope_provider() -> None:
    app = Hinoki(include=[Tickets])
    text = render_action_text(describe_action_detail(app, find_route(app)))
    assert "close" in text


def test_openapi_lists_the_action() -> None:
    paths = Hinoki(include=[Tickets]).openapi()["paths"]
    assert "post" in paths["/tickets/{item_id}/close"]


@soft_delete()
class Folder(Model, table="act_folders"):
    id: UUID = uuid_pk()
    tenant_id: str
    deleted_at: datetime | None = None


class Doc(Model, table="act_docs"):
    id: UUID = uuid_pk()
    folder_id: UUID = foreign_key(
        Folder, on_delete=OnDelete.CASCADE, related_name="docs"
    )


class DocOut(Schema):
    id: UUID


class FolderOut(Schema):
    id: UUID


@crud(Folder, path="/folders", read=FolderOut, delete=True, access=access)
class Folders(TenantMixin, SoftDeleteMixin): ...


@crud(Doc, path="/docs", read=DocOut, access=access)
class Docs(FolderTenant): ...


FOLDER, DOC = UUID(int=31), UUID(int=32)


async def test_restore_brings_the_children_back_into_view(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path / 'sd.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Folder, Doc):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Folder.acreate(id=FOLDER, tenant_id="t-a")
            await Doc.acreate(id=DOC, folder_id=FOLDER)
            app = Hinoki(include=[Folders, Docs], modules=[DatabaseModule(url)])
            async with ASGIClient(app) as c:
                mine, other = bearer("t-a"), bearer("t-b")
                assert (await c.get(f"/docs/{DOC}", headers=mine)).status == 200
                assert (
                    await c.delete(f"/folders/{FOLDER}", headers=mine)
                ).status == 204
                assert (await c.get(f"/docs/{DOC}", headers=mine)).status == 404
                assert await Doc.all().acount() == 1
                wrong = await c.post(f"/folders/{FOLDER}/restore", headers=other)
                assert wrong.status == 404
                assert (await c.get(f"/docs/{DOC}", headers=mine)).status == 404
                right = await c.post(f"/folders/{FOLDER}/restore", headers=mine)
                assert right.status == 200
                assert (await c.get(f"/docs/{DOC}", headers=mine)).status == 200
    finally:
        database.close()
