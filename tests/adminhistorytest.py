"""The built-in History page (``Admin(history=...)``)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hinoki import Hinoki
from hinoki.admin import Admin, AuditEntry, ModelAdmin
from hinoki.admin.users import migrations_path
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, field, migrator, use_database
from hinoki.testing import ASGIClient
from tests.adminactionstest import SECRET, login_with_grants
from tests.adminusersuitest import accounts


class Ledger(Model, table="history_ledgers"):
    id: int = field(primary_key=True, default=0)
    title: str


class LedgerAdmin(ModelAdmin[Ledger]):
    slug = "ledgers"
    columns = ("title",)


def entry(target_id: str, summary: str) -> AuditEntry:
    return AuditEntry(
        action="ledgers.change",
        actor="alice",
        target_type="ledgers",
        target_id=target_id,
        summary=summary,
        occurred_at=datetime(2026, 1, 2, 3, 4, tzinfo=UTC),
    )


def test_history_must_be_async() -> None:
    def blocking(kind: str, key: str, limit: int) -> list[AuditEntry]:
        return []

    with pytest.raises(RegistrationError, match="history must be an async"):
        Admin(users=accounts(), secret=SECRET, history=blocking)  # type: ignore[arg-type]


async def test_history_lists_the_entries_of_one_row_and_escapes_them(
    tmp_path: Path,
) -> None:
    asked: list[tuple[str, str, int]] = []

    async def history(kind: str, key: str, limit: int) -> Sequence[AuditEntry]:
        asked.append((kind, key, limit))
        return [entry(key, "title <b>x</b>")] if key == "1" else []

    site = Admin(users=accounts(), secret=SECRET, history=history)
    site.register(LedgerAdmin)
    url = f"sqlite://{tmp_path / 'history.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE history_ledgers (id integer PRIMARY KEY, title text NOT NULL)"
    )
    await database.aexecute("INSERT INTO history_ledgers VALUES (1, 'a'), (2, 'b')")
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                headers = await login_with_grants(
                    client, site, "reader", [("ledgers", "view")]
                )
                shown = await client.get("/admin/ledgers/1/history", headers=headers)
                empty = await client.get("/admin/ledgers/2/history", headers=headers)
                missing = await client.get("/admin/ledgers/9/history", headers=headers)
                anonymous = await client.get("/admin/ledgers/1/history")
        text = shown.raw.decode()
        assert shown.status == 200 and "2026-01-02 03:04" in text
        assert "title &lt;b&gt;x&lt;/b&gt;" in text and "<b>x</b>" not in text
        assert "No changes recorded." in empty.raw.decode()
        assert missing.status == 404
        assert anonymous.status in {303, 401, 404}
        assert asked == [("ledgers", "1", 50), ("ledgers", "2", 50)]
    finally:
        database.close()


async def test_without_a_history_source_the_page_does_not_exist(
    tmp_path: Path,
) -> None:
    site = Admin(users=accounts(), secret=SECRET)
    site.register(LedgerAdmin)
    url = f"sqlite://{tmp_path / 'nohistory.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE history_ledgers (id integer PRIMARY KEY, title text NOT NULL)"
    )
    await database.aexecute("INSERT INTO history_ledgers VALUES (1, 'a')")
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                headers = await login_with_grants(
                    client, site, "reader", [("ledgers", "view")]
                )
                reply = await client.get("/admin/ledgers/1/history", headers=headers)
        assert reply.status == 404
    finally:
        database.close()
