"""Built-in mixins beyond ownership: ``TenantMixin`` on two resources with
different tenant columns, and ``AuditMixin`` with its transaction semantics."""

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import ClassVar
from uuid import UUID

import pytest

from hinoki import Access, Hinoki, Schema, crud
from hinoki.cli.actioninfo import (
    describe_action_detail,
    find_action,
    render_action_text,
)
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, use_database, uuid_pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.resources import AuditEvent, AuditMixin, TenantMixin
from hinoki.testing import ASGIClient

KEY = JWTKey("k1", "HS256", os.urandom(32))


class Tokens(ClaimsJWTAuth):
    keys: ClassVar[tuple[JWTKey, ...]] = (KEY,)


AUTH = Tokens()
access = Access(auth=AUTH)


def bearer(tenant: str) -> dict[str, str]:
    token = AUTH.issue({"sub": "u", "tenant": tenant}, ttl=300)
    return {"authorization": f"Bearer {token}"}


class Doc(Model, table="bm_docs"):
    id: UUID = uuid_pk()
    tenant_id: str
    title: str


class Invoice(Model, table="bm_invoices"):
    id: UUID = uuid_pk()
    org_id: str
    number: str


class DocOut(Schema):
    id: UUID
    title: str


class DocIn(Schema):
    title: str


class InvoiceOut(Schema):
    id: UUID
    number: str


@crud(Doc, path="/docs", read=DocOut, delete=True, access=access)
class Docs(TenantMixin): ...


class OrgScoped(TenantMixin):
    owner_column = "org_id"


@crud(Invoice, path="/invoices", read=InvoiceOut, delete=True, access=access)
class Invoices(OrgScoped): ...


class Recorder:
    def __init__(self) -> None:
        self.inside: list[AuditEvent] = []
        self.after: list[AuditEvent] = []
        self.fail_inside = False
        self.fail_after = False


RECORD = Recorder()


@crud(Doc, path="/audited", read=DocOut, create=DocIn, delete=True, access=access)
class Audited(TenantMixin, AuditMixin):
    async def audit(self, event: AuditEvent) -> None:
        if RECORD.fail_inside:
            raise RuntimeError("audit store down")
        RECORD.inside.append(event)

    async def audit_after_commit(self, event: AuditEvent) -> None:
        RECORD.after.append(event)
        if RECORD.fail_after:
            raise RuntimeError("notifier down")


DOC_A, DOC_B, INV_A, INV_B = (UUID(int=n) for n in (1, 2, 3, 4))


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    RECORD.inside.clear()
    RECORD.after.clear()
    RECORD.fail_inside = RECORD.fail_after = False
    url = f"sqlite://{tmp_path / 'bm.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        for model in (Doc, Invoice):
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Doc.acreate(id=DOC_A, tenant_id="t-a", title="a")
            await Doc.acreate(id=DOC_B, tenant_id="t-b", title="b")
            await Invoice.acreate(id=INV_A, org_id="t-a", number="1")
            await Invoice.acreate(id=INV_B, org_id="t-b", number="2")
        app = Hinoki(include=[Docs, Invoices, Audited], modules=[DatabaseModule(url)])
        async with ASGIClient(app) as c:
            with use_database(database):
                yield c
    finally:
        database.close()


@pytest.mark.parametrize(
    ("base", "mine", "theirs"),
    [("/docs", DOC_A, DOC_B), ("/invoices", INV_A, INV_B)],
)
async def test_tenant_scope_covers_reads_and_deletes_on_both_columns(
    client: ASGIClient, base: str, mine: UUID, theirs: UUID
) -> None:
    headers = bearer("t-a")
    assert (await client.get(f"{base}/{mine}", headers=headers)).status == 200
    assert (await client.get(f"{base}/{theirs}", headers=headers)).status == 404
    assert (await client.delete(f"{base}/{theirs}", headers=headers)).status == 404
    assert (await client.delete(f"{base}/{mine}", headers=headers)).status == 204


async def test_audit_after_commit_follows_the_write(client: ASGIClient) -> None:
    reply = await client.post("/audited", json={"title": "n"}, headers=bearer("t-a"))
    assert reply.status == 201, reply.body
    await client.delete(f"/audited/{DOC_A}", headers=bearer("t-a"))
    assert [e.action for e in RECORD.inside] == ["create", "delete"]
    assert [e.phase for e in RECORD.after] == ["after_commit"] * 2
    assert RECORD.after[1].key == DOC_A
    assert RECORD.after[1].model == "Doc"


async def test_a_failing_in_transaction_audit_rolls_the_write_back(
    client: ASGIClient,
) -> None:
    RECORD.fail_inside = True
    reply = await client.delete(f"/audited/{DOC_A}", headers=bearer("t-a"))
    assert reply.status == 500
    assert await Doc.filter(id=DOC_A).acount() == 1
    assert RECORD.after == []


async def test_a_failing_after_commit_audit_keeps_the_write(
    client: ASGIClient,
) -> None:
    RECORD.fail_after = True
    reply = await client.delete(f"/audited/{DOC_A}", headers=bearer("t-a"))
    assert reply.status == 204
    assert await Doc.filter(id=DOC_A).acount() == 0


async def test_another_tenant_is_not_audited(client: ASGIClient) -> None:
    await client.delete(f"/audited/{DOC_B}", headers=bearer("t-a"))
    assert RECORD.inside == [] and RECORD.after == []


def test_doctor_names_the_audit_and_tenant_providers() -> None:
    app = Hinoki(include=[Audited])
    route = find_action(app, "DELETE:/audited/{item_id}")
    assert route is not None
    detail = describe_action_detail(app, route)
    providers = detail["crud"]["providers"]
    assert providers["audit_from"]["audit"].endswith(".Audited")
    assert providers["query"]["row_scope_from"]["owner_column"].endswith(".TenantMixin")
    assert "audit:" in render_action_text(detail)
