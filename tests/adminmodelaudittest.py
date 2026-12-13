"""Automatic model audit tests (``Admin(audit_models=True)``)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from hinoki import Hinoki
from hinoki.admin import Admin, AuditEntry, Extra, ModelAdmin, Refusal, action
from hinoki.admin.csrf import CONFIRM_FIELD
from hinoki.admin.users import migrations_path
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, field, migrator, soft_delete, use_database
from hinoki.testing import ASGIClient
from tests.adminactionstest import SECRET, login_with_grants, text
from tests.adminusersuitest import accounts, token_of


@soft_delete()
class AuditedItem(Model, table="audit_items"):
    id: int = field(primary_key=True, default=0)
    title: str
    secret_note: str
    internal_code: str = ""
    deleted_at: datetime | None = None


# Dynamically attach enough columns so joined field names exceed 500 chars.
class WideItem(Model, table="audit_wide_items"):
    id: int = field(primary_key=True, default=0)
    very_long_descriptive_column_name_01: str = ""
    very_long_descriptive_column_name_02: str = ""
    very_long_descriptive_column_name_03: str = ""
    very_long_descriptive_column_name_04: str = ""
    very_long_descriptive_column_name_05: str = ""
    very_long_descriptive_column_name_06: str = ""
    very_long_descriptive_column_name_07: str = ""
    very_long_descriptive_column_name_08: str = ""
    very_long_descriptive_column_name_09: str = ""
    very_long_descriptive_column_name_10: str = ""
    very_long_descriptive_column_name_11: str = ""
    very_long_descriptive_column_name_12: str = ""
    very_long_descriptive_column_name_13: str = ""
    very_long_descriptive_column_name_14: str = ""
    very_long_descriptive_column_name_15: str = ""
    very_long_descriptive_column_name_16: str = ""


class ModelAuditLog(Model, table="audit_model_logs"):
    id: str = field(primary_key=True, default_factory=lambda: str(uuid4()))
    seq: int = 0
    action: str
    actor: str
    target_type: str
    target_id: str
    summary: str


def _csrf_headers(headers: dict[str, str], site: Admin, csrf: str) -> dict[str, str]:
    return {
        **headers,
        "content-type": "application/x-www-form-urlencoded",
        "cookie": f"{headers['cookie']}; {site.csrf.cookie}={csrf}",
    }


def _confirm_value(html: str) -> str:
    marker = f'name="{CONFIRM_FIELD}" value="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


async def _setup_db(url: str) -> Database:
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE audit_items ("
        "id integer PRIMARY KEY, title text NOT NULL, "
        "secret_note text NOT NULL, internal_code text NOT NULL, "
        "deleted_at text)"
    )
    wide_cols = ", ".join(
        f"very_long_descriptive_column_name_{i:02d} text NOT NULL DEFAULT ''"
        for i in range(1, 17)
    )
    await database.aexecute(
        f"CREATE TABLE audit_wide_items (id integer PRIMARY KEY, {wide_cols})"
    )
    await database.aexecute(
        "CREATE TABLE audit_model_logs ("
        "id text PRIMARY KEY, seq integer NOT NULL, action text NOT NULL, "
        "actor text NOT NULL, target_type text NOT NULL, "
        "target_id text NOT NULL, summary text NOT NULL)"
    )
    return database


def test_audit_models_without_audit_sink_raises_registration_error() -> None:
    with pytest.raises(RegistrationError, match="audit_models=True"):
        Admin(users=accounts(), secret=SECRET, audit_models=True)


async def test_audit_models_off_by_default_writes_nothing(tmp_path: Path) -> None:
    recorded: list[AuditEntry] = []

    async def sink(entry: AuditEntry) -> None:
        recorded.append(entry)

    class ItemAdmin(ModelAdmin[AuditedItem]):
        slug = "items"
        columns = ("title",)
        exclude = ("internal_code",)

    site = Admin(users=accounts(), secret=SECRET, audit=sink)
    assert site.audit_models is False
    site.register(ItemAdmin)
    url = f"sqlite://{tmp_path / 'audit_off.sqlite3'}"
    database = await _setup_db(url)
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                headers = await login_with_grants(
                    client, site, "staff", [("items", "view"), ("items", "add")]
                )
                page = await client.get("/admin/items/new", headers=headers)
                csrf = token_of(page)
                reply = await client.post(
                    "/admin/items/add",
                    body=urlencode(
                        [
                            ("csrf", csrf),
                            ("title", "Hello"),
                            ("secret_note", "topsecret"),
                        ]
                    ).encode(),
                    headers=_csrf_headers(headers, site, csrf),
                )
                assert reply.status == 303
                assert recorded == []
    finally:
        database.close()


async def test_audit_models_writes_field_names_no_secrets_and_caps_summary(  # noqa: PLR0915
    tmp_path: Path,
) -> None:
    recorded: list[AuditEntry] = []

    async def sink(entry: AuditEntry) -> None:
        recorded.append(entry)
        await ModelAuditLog.acreate(
            action=entry.action,
            actor=entry.actor,
            target_type=entry.target_type,
            target_id=entry.target_id,
            summary=entry.summary,
        )

    class ItemAdmin(ModelAdmin[AuditedItem]):
        slug = "items"
        columns = ("title",)
        exclude = ("internal_code",)
        extra_fields = (Extra("secret_pin", kind="password", label="Secret PIN"),)
        allow_hard_delete = True

        # Override save to prove audit still runs in the view savepoint.
        async def save(
            self,
            values: dict[str, Any],
            principal: Any,
            row: AuditedItem | None = None,
        ) -> AuditedItem:
            cleaned = {k: v for k, v in values.items() if k != "secret_pin"}
            if row is None:
                cleaned = {**cleaned, "id": 10, "internal_code": "INTERNAL-VAL"}
            return await super().save(cleaned, principal, row)

        @action("Touch", confirm="Touch selected?")
        async def touch(self, rows: tuple[AuditedItem, ...], principal: Any) -> None:
            return None

        def can(self, principal: Any, act: str, row: AuditedItem | None = None) -> bool:
            if act == "touch":
                return super().can(principal, "change", row)
            return super().can(principal, act, row)

    class WideAdmin(ModelAdmin[WideItem]):
        slug = "wide"
        columns = ("very_long_descriptive_column_name_01",)

        async def save(
            self,
            values: dict[str, Any],
            principal: Any,
            row: WideItem | None = None,
        ) -> WideItem:
            if row is None:
                values = {**values, "id": 1}
            return await super().save(values, principal, row)

    site = Admin(users=accounts(), secret=SECRET, audit=sink, audit_models=True)
    site.register(ItemAdmin)
    site.register(WideAdmin)
    url = f"sqlite://{tmp_path / 'audit_on.sqlite3'}"
    database = await _setup_db(url)
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                headers = await login_with_grants(
                    client,
                    site,
                    "auditor",
                    [
                        ("items", "view"),
                        ("items", "add"),
                        ("items", "change"),
                        ("items", "delete"),
                        ("wide", "view"),
                        ("wide", "add"),
                    ],
                )

                # 1. Add: only non-secret, non-excluded field names; never values
                add_page = await client.get("/admin/items/new", headers=headers)
                csrf = token_of(add_page)
                add_reply = await client.post(
                    "/admin/items/add",
                    body=urlencode(
                        [
                            ("csrf", csrf),
                            ("title", "SECRET_TITLE_VALUE"),
                            ("secret_note", "NOTE_VAL"),
                            ("secret_pin", "SUPER_SECRET_PIN"),
                        ]
                    ).encode(),
                    headers=_csrf_headers(headers, site, csrf),
                )
                assert add_reply.status == 303
                assert len(recorded) == 1
                entry_add = recorded[-1]
                assert entry_add.target_type == "items"
                assert entry_add.target_id == "10"
                assert "title" in entry_add.summary
                assert "secret_pin" not in entry_add.summary
                assert "internal_code" not in entry_add.summary
                assert "SECRET_TITLE_VALUE" not in entry_add.summary
                assert "NOTE_VAL" not in entry_add.summary
                assert "SUPER_SECRET_PIN" not in entry_add.summary
                assert "INTERNAL-VAL" not in entry_add.summary

                # 2. Change: only changed field names
                edit_page = await client.get("/admin/items/10", headers=headers)
                edit_csrf = token_of(edit_page)
                edit_reply = await client.post(
                    "/admin/items/10",
                    body=urlencode(
                        [
                            ("csrf", edit_csrf),
                            ("title", "NEW_TITLE_VALUE"),
                            ("secret_note", "NOTE_VAL"),
                            ("secret_pin", "NEW_SECRET_PIN"),
                        ]
                    ).encode(),
                    headers=_csrf_headers(headers, site, edit_csrf),
                )
                assert edit_reply.status == 303
                assert len(recorded) == 2
                entry_edit = recorded[-1]
                assert entry_edit.target_id == "10"
                assert entry_edit.summary == "title"
                assert "NEW_TITLE_VALUE" not in entry_edit.summary
                assert "NEW_SECRET_PIN" not in entry_edit.summary

                # 3. Single delete
                del_ask = await client.post(
                    "/admin/items/10/delete",
                    body=urlencode([("csrf", edit_csrf)]).encode(),
                    headers=_csrf_headers(headers, site, edit_csrf),
                )
                assert del_ask.status == 200
                del_csrf = token_of(del_ask)
                del_reply = await client.post(
                    "/admin/items/10/delete",
                    body=urlencode(
                        [
                            ("csrf", del_csrf),
                            (CONFIRM_FIELD, _confirm_value(text(del_ask))),
                        ]
                    ).encode(),
                    headers=_csrf_headers(headers, site, del_csrf),
                )
                assert del_reply.status == 303
                assert len(recorded) == 3
                assert recorded[-1].target_id == "10"

                # 4. Wide model summary capped at 500 chars
                wide_page = await client.get("/admin/wide/new", headers=headers)
                wide_csrf = token_of(wide_page)
                wide_data = [("csrf", wide_csrf)] + [
                    (f"very_long_descriptive_column_name_{i:02d}", f"v{i}")
                    for i in range(1, 17)
                ]
                wide_reply = await client.post(
                    "/admin/wide/add",
                    body=urlencode(wide_data).encode(),
                    headers=_csrf_headers(headers, site, wide_csrf),
                )
                assert wide_reply.status == 303
                assert len(recorded[-1].summary) <= 500
    finally:
        database.close()


async def _do_bulk(
    client: ASGIClient,
    site: Admin,
    headers: dict[str, str],
    act: str,
    ids: list[int],
    *,
    deleted: bool = False,
) -> Any:
    q = "deleted=1" if deleted else ""
    lp = await client.get("/admin/items", query=q, headers=headers)
    csrf = token_of(lp)
    path = "/admin/items/bulk"
    ask = await client.post(
        path,
        query=q,
        body=urlencode(
            [("csrf", csrf), ("action", act)] + [("ids", str(i)) for i in ids]
        ).encode(),
        headers=_csrf_headers(headers, site, csrf),
    )
    assert ask.status == 200
    c_csrf = token_of(ask)
    return await client.post(
        path,
        query=q,
        body=urlencode(
            [
                ("csrf", c_csrf),
                ("action", act),
                (CONFIRM_FIELD, _confirm_value(text(ask))),
            ]
            + [("ids", str(i)) for i in ids]
        ).encode(),
        headers=_csrf_headers(headers, site, c_csrf),
    )


async def test_audit_models_bulk_one_per_row_and_rollback_leaves_no_entry(
    tmp_path: Path,
) -> None:
    seq = 0

    async def sink(entry: AuditEntry) -> None:
        nonlocal seq
        seq += 1
        await ModelAuditLog.acreate(
            seq=seq,
            action=entry.action,
            actor=entry.actor,
            target_type=entry.target_type,
            target_id=entry.target_id,
            summary=entry.summary,
        )

    class ItemAdmin(ModelAdmin[AuditedItem]):
        slug = "items"
        columns = ("title",)
        exclude = ("internal_code",)
        allow_hard_delete = True

        @action("Touch", confirm="Touch selected?")
        async def touch(self, rows: tuple[AuditedItem, ...], principal: Any) -> None:
            return None

        def can(self, principal: Any, act: str, row: AuditedItem | None = None) -> bool:
            if act == "touch":
                return super().can(principal, "change", row)
            return super().can(principal, act, row)

        async def remove(self, row: AuditedItem, principal: Any) -> None:
            if row.title == "protected":
                raise Refusal("Cannot remove protected row.")
            await super().remove(row, principal)

    site = Admin(users=accounts(), secret=SECRET, audit=sink, audit_models=True)
    site.register(ItemAdmin)
    url = f"sqlite://{tmp_path / 'audit_bulk.sqlite3'}"
    database = await _setup_db(url)
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                await AuditedItem.acreate(
                    id=1,
                    title="one",
                    secret_note="s1",  # noqa: S106
                    internal_code="c1",
                )
                await AuditedItem.acreate(
                    id=2,
                    title="two",
                    secret_note="s2",  # noqa: S106
                    internal_code="c2",
                )
                await AuditedItem.acreate(
                    id=3,
                    title="protected",
                    secret_note="s3",  # noqa: S106
                    internal_code="c3",
                )
                headers = await login_with_grants(
                    client,
                    site,
                    "bulkadmin",
                    [
                        ("items", "view"),
                        ("items", "change"),
                        ("items", "delete"),
                    ],
                )

                # 1. Custom @action writes one entry per row
                r_touch = await _do_bulk(client, site, headers, "touch", [1, 2])
                assert r_touch.status == 303
                logs = await ModelAuditLog.all().order_by("seq")
                assert [log.target_id for log in logs] == ["1", "2"]

                # 2. Bulk delete rollback on row 3 leaves NO new entry (not even row 1)
                r_fail = await _do_bulk(client, site, headers, "delete", [1, 3])
                assert r_fail.status == 409
                logs_after_fail = await ModelAuditLog.all().order_by("seq")
                assert len(logs_after_fail) == 2

                # 3. Bulk delete (soft delete) writes one per row
                r_del = await _do_bulk(client, site, headers, "delete", [1, 2])
                assert r_del.status == 303
                logs_after_del = await ModelAuditLog.all().order_by("seq")
                assert len(logs_after_del) == 4
                assert [log.target_id for log in logs_after_del[2:]] == ["1", "2"]

                # 4. Bulk restore writes one per row
                r_res = await _do_bulk(
                    client, site, headers, "restore", [1, 2], deleted=True
                )
                assert r_res.status == 303
                logs_after_res = await ModelAuditLog.all().order_by("seq")
                assert len(logs_after_res) == 6

                # 5. Bulk hard-delete writes one per row
                await _do_bulk(client, site, headers, "delete", [1, 2])
                r_hd = await _do_bulk(
                    client, site, headers, "hard-delete", [1, 2], deleted=True
                )
                assert r_hd.status == 303
                logs_after_hd = await ModelAuditLog.all().order_by("seq")
                assert len(logs_after_hd) == 10
    finally:
        database.close()
