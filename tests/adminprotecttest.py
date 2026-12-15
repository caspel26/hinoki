"""PROTECT- and RESTRICT-aware deletes in ``hinoki.admin``."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import Admin, ModelAdmin
from hinoki.auth import BaseAuth, Credentials
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, OnDelete, QuerySet, field, foreign_key, use_database
from hinoki.resources import RowScope
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET

FORM = {"content-type": "application/x-www-form-urlencoded"}


class Account(Model, table="ap_accounts"):
    id: int = field(primary_key=True)
    name: str


class Invoice(Model, table="ap_invoices"):
    id: int = field(primary_key=True)
    account_id: int = foreign_key(
        Account, on_delete=OnDelete.PROTECT, enforce="python", related_name="invoices"
    )
    code: str
    tenant: str = "ours"


class Contract(Model, table="ap_contracts"):
    id: int = field(primary_key=True)
    account_id: int = foreign_key(
        Account, on_delete=OnDelete.RESTRICT, related_name="contracts"
    )
    title: str


class HeaderAuth(BaseAuth[str]):
    async def authenticate(self, credentials: Credentials) -> Caller[str]:
        user = credentials.headers.get("x-user", "alice")
        perms = set(credentials.headers.get("x-perms", "*").split(","))
        return Caller(id=user, user=user, permissions=perms)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite://{tmp_path / 'protect.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE ap_accounts (id integer PRIMARY KEY, name text NOT NULL)"
    )
    await opened.aexecute(
        "CREATE TABLE ap_invoices ("
        "id integer PRIMARY KEY, "
        "account_id integer NOT NULL REFERENCES ap_accounts(id), "
        "code text NOT NULL, tenant text NOT NULL)"
    )
    await opened.aexecute(
        "CREATE TABLE ap_contracts ("
        "id integer PRIMARY KEY, "
        "account_id integer NOT NULL REFERENCES ap_accounts(id), "
        "title text NOT NULL)"
    )
    await opened.aexecute(
        "INSERT INTO ap_accounts (id, name) VALUES "
        "(1, 'Acme'), (2, 'Empty'), (3, 'Restricted')"
    )
    await opened.aexecute(
        "INSERT INTO ap_invoices (id, account_id, code, tenant) VALUES "
        "(10, 1, 'INV-100', 'ours'), (11, 1, 'INV-SECRET', 'other')"
    )
    await opened.aexecute(
        "INSERT INTO ap_contracts (id, account_id, title) VALUES (20, 3, 'MSA-2026')"
    )
    with use_database(opened):
        yield url
    opened.close()


def make_app(
    url: str,
    *,
    register_invoices: bool = True,
    allow_invoice_view: bool = True,
    hidden_prefix: str | None = None,
) -> Hinoki:
    site = Admin(access=Access(auth=HeaderAuth(), permissions=[]), secret=SECRET)

    @site.admin(Account)
    class AccountAdmin(ModelAdmin[Account]):
        slug = "accounts"
        columns = ("name",)
        bulk_delete = True

    if register_invoices:

        @site.admin(Invoice)
        class InvoiceAdmin(ModelAdmin[Invoice]):
            slug = "invoices"
            columns = ("code",)

            def queryset(self, principal: Caller[Any]) -> QuerySet[Invoice]:
                return Invoice.filter(tenant="ours")

            def can(
                self, principal: Caller[Any], action: str, row: Invoice | None = None
            ) -> bool:
                if row is not None and hidden_prefix is not None:
                    return row.code.startswith(hidden_prefix) is False
                return allow_invoice_view

    @site.admin(Contract)
    class ContractAdmin(ModelAdmin[Contract]):
        slug = "contracts"
        columns = ("title",)

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


async def _csrf(
    client: ASGIClient, path: str = "/admin/accounts"
) -> tuple[str, dict[str, str]]:
    reply = await client.get(path)
    assert reply.status == 200, reply.raw
    match = re.search(r'name="csrf" value="([^"]+)"', reply.raw.decode())
    assert match is not None
    return match[1], {"cookie": f"hinoki_csrf={match[1]}"}


async def test_delete_page_lists_protected_dependents_and_refuses(
    database: str,
) -> None:
    app = make_app(database)
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/accounts/1/delete")
        html = shown.raw.decode()
        assert shown.status == 409, html
        assert "Invoices" in html
        assert "INV-100" in html
        # Out-of-scope dependent row title is never leaked
        assert "INV-SECRET" not in html
        assert "_confirmed" not in html
        assert 'type="submit"' not in html

        # Direct POST to delete is also refused with the clear page, row survives
        csrf, hdrs = await _csrf(client)
        posted = await client.post(
            "/admin/accounts/1/delete",
            body=urlencode({"csrf": csrf}).encode(),
            headers={**FORM, **hdrs},
        )
        assert posted.status == 409
        assert "INV-100" in posted.raw.decode()
        assert await Account.filter(id=1).aexists() is True


async def test_delete_page_lists_database_restrict_dependents(database: str) -> None:
    app = make_app(database)
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/accounts/3/delete")
        html = shown.raw.decode()
        assert shown.status == 409, html
        assert "Contracts" in html
        assert "MSA-2026" in html
        assert "_confirmed" not in html


async def test_unviewable_protected_dependents_still_block_without_leaking(
    database: str,
) -> None:
    for register, allow in ((False, True), (True, False)):
        app = make_app(database, register_invoices=register, allow_invoice_view=allow)
        async with ASGIClient(app) as client:
            shown = await client.get("/admin/accounts/1/delete")
            html = shown.raw.decode()
            assert shown.status == 409, html
            assert "INV-100" not in html
            assert "INV-SECRET" not in html
            assert "Invoices" not in html
            assert "_confirmed" not in html


async def test_the_list_and_the_count_cover_the_same_viewable_rows(
    database: str,
) -> None:
    await Account.acreate(id=4, name="Busy")
    for number in range(22):
        await Invoice.acreate(id=100 + number, account_id=4, code=f"HIDE-{number}")
    for number in range(3):
        await Invoice.acreate(id=200 + number, account_id=4, code=f"SHOW-{number}")
    app = make_app(database, hidden_prefix="HIDE")
    async with ASGIClient(app) as client:
        html = (await client.get("/admin/accounts/4/delete")).raw.decode()

    assert "Invoices (3)" in html
    assert all(f"SHOW-{number}" in html for number in range(3))
    assert "HIDE" not in html
    assert "And " not in html


async def test_bulk_delete_refuses_when_protected_dependents_exist(
    database: str,
) -> None:
    app = make_app(database)
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf(client)
        reply = await client.post(
            "/admin/accounts/bulk",
            body=urlencode(
                [("csrf", csrf), ("action", "delete"), ("ids", "1"), ("ids", "2")]
            ).encode(),
            headers={**FORM, **hdrs},
        )
        html = reply.raw.decode()
        assert reply.status == 409, html
        assert "INV-100" in html
        assert "_confirmed" not in html
        assert await Account.filter(id=1).aexists() is True
        assert await Account.filter(id=2).aexists() is True


async def test_unreferenced_row_deletes_normally(database: str) -> None:
    app = make_app(database)
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/accounts/2/delete")
        html = shown.raw.decode()
        assert shown.status == 200, html
        token = re.search(r'name="_confirmed" value="([^"]+)"', html)
        csrf = re.search(r'name="csrf" value="([^"]+)"', html)
        assert token is not None and csrf is not None
        done = await client.post(
            "/admin/accounts/2/delete",
            body=urlencode({"csrf": csrf[1], "_confirmed": token[1]}).encode(),
            headers={**FORM, "cookie": f"hinoki_csrf={csrf[1]}"},
        )
        assert done.status == 303
        assert await Account.filter(id=2).aexists() is False


async def test_model_admin_scope_filters_queryset_and_enforces_can(
    database: str,
) -> None:
    _ = database
    site = Admin(
        access=Access(auth=HeaderAuth(), permissions=[]),
        secret=SECRET,
    )

    @site.admin(Invoice)
    class ScopedInvoiceAdmin(ModelAdmin[Invoice]):
        slug = "invoices"
        scope = RowScope.by_caller(Invoice, "tenant")

    site.prepare()
    caller = Caller(id="ours", user=None)
    other = Caller(id="theirs", user=None)
    entry = site.models["invoices"]

    rows = await entry.queryset(caller).order_by("id")
    assert [r.code for r in rows] == ["INV-100"]
    ours_row = rows[0]
    theirs_row = Invoice(id=99, account_id=1, code="INV-999", tenant="theirs")
    assert entry.can(caller, "view", ours_row) is True
    assert entry.can(caller, "change", ours_row) is True
    assert entry.can(caller, "view", theirs_row) is False
    assert entry.can(other, "view", ours_row) is False
    assert entry.can(Caller(id="", user=None), "view") is False
