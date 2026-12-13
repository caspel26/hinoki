"""Python-side ``on_delete`` (``foreign_key(..., enforce="python")``): deleting a
parent deletes, nulls or protects its children inside one transaction."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, Schema, crud, db, errors, http
from hinoki.core import DatabaseError
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, OnDelete, cascade, field, foreign_key, use_database
from hinoki.orm.migrations import column_state
from hinoki.orm.options import soft_delete
from hinoki.orm.queryset import QuerySet
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core
from hinoki.testing import ASGIClient


class Org(Model, table="pc_org"):
    id: int = field(primary_key=True)
    name: str


class Team(Model, table="pc_team"):
    id: int = field(primary_key=True)
    org_id: int = foreign_key(Org, on_delete=OnDelete.CASCADE, enforce="python")


class Member(Model, table="pc_member"):
    id: int = field(primary_key=True)
    team_id: int = foreign_key(Team, on_delete=OnDelete.CASCADE, enforce="python")


class Note(Model, table="pc_note"):
    id: int = field(primary_key=True)
    org_id: int | None = foreign_key(Org, on_delete=OnDelete.SET_NULL, enforce="python")


class Vendor(Model, table="pc_vendor"):
    id: int = field(primary_key=True)


class Bill(Model, table="pc_bill"):
    id: int = field(primary_key=True)
    vendor_id: int = foreign_key(Vendor, on_delete=OnDelete.RESTRICT, enforce="python")


class Plain(Model, table="pc_plain"):
    id: int = field(primary_key=True)


class PlainChild(Model, table="pc_plain_child"):
    id: int = field(primary_key=True)
    plain_id: int = foreign_key(Plain, on_delete=OnDelete.CASCADE)


DDL = (
    "PRAGMA foreign_keys = ON",
    "CREATE TABLE pc_org (id INTEGER PRIMARY KEY, name TEXT NOT NULL)",
    "CREATE TABLE pc_team (id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL "
    "REFERENCES pc_org(id) ON DELETE NO ACTION)",
    "CREATE TABLE pc_member (id INTEGER PRIMARY KEY, team_id INTEGER NOT NULL "
    "REFERENCES pc_team(id) ON DELETE NO ACTION)",
    "CREATE TABLE pc_note (id INTEGER PRIMARY KEY, org_id INTEGER "
    "REFERENCES pc_org(id) ON DELETE NO ACTION)",
    "CREATE TABLE pc_vendor (id INTEGER PRIMARY KEY)",
    "CREATE TABLE pc_bill (id INTEGER PRIMARY KEY, vendor_id INTEGER NOT NULL "
    "REFERENCES pc_vendor(id) ON DELETE NO ACTION)",
    "CREATE TABLE pc_plain (id INTEGER PRIMARY KEY)",
    "CREATE TABLE pc_plain_child (id INTEGER PRIMARY KEY, plain_id INTEGER NOT NULL "
    "REFERENCES pc_plain(id) ON DELETE CASCADE)",
)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    opened = await Database.connect(f"sqlite://{tmp_path / 'cascade.sqlite3'}")
    for statement in DDL:
        await opened.aexecute(statement)
    await opened.aexecute("INSERT INTO pc_org (id, name) VALUES (1, 'a'), (2, 'b')")
    await opened.aexecute("INSERT INTO pc_team (id, org_id) VALUES (10, 1), (20, 2)")
    await opened.aexecute(
        "INSERT INTO pc_member (id, team_id) VALUES (100, 10), (101, 10), (200, 20)"
    )
    await opened.aexecute("INSERT INTO pc_note (id, org_id) VALUES (1, 1), (2, 2)")
    try:
        with use_database(opened):
            yield opened
    finally:
        opened.close()


async def ids(database: Database, table: str) -> list[int]:
    rows = await database.afetch(f"SELECT id FROM {table} ORDER BY id")  # noqa: S608
    return [row["id"] for row in rows]


async def test_cascade_deletes_two_levels_and_nulls_set_null(
    database: Database,
) -> None:
    async with db.atomic():
        assert await Org.filter(id=1).adelete() == 1
    assert await ids(database, "pc_org") == [2]
    assert await ids(database, "pc_team") == [20]
    assert await ids(database, "pc_member") == [200]
    notes = await database.afetch("SELECT id, org_id FROM pc_note ORDER BY id")
    assert [(r["id"], r["org_id"]) for r in notes] == [(1, None), (2, 2)]


async def test_hard_delete_applies_the_rules_too(database: Database) -> None:
    async with db.atomic():
        org = await Org.filter(id=2).aget()
        assert await org.ahard_delete() == 1
    assert await ids(database, "pc_team") == [10]
    assert await ids(database, "pc_member") == [100, 101]


async def test_delete_without_a_transaction_is_an_error(database: Database) -> None:
    with pytest.raises(DatabaseError, match="python on_delete needs atomic"):
        await Org.filter(id=1).adelete()
    assert await ids(database, "pc_org") == [1, 2]
    assert await ids(database, "pc_member") == [100, 101, 200]


async def test_restrict_refuses_and_deletes_nothing(database: Database) -> None:
    await database.aexecute("INSERT INTO pc_vendor (id) VALUES (1), (2)")
    await database.aexecute("INSERT INTO pc_bill (id, vendor_id) VALUES (7, 1)")
    async with db.atomic():
        with pytest.raises(cascade.ProtectedError, match=r"Bill\.vendor_id"):
            await Vendor.filter(id__in=[1, 2]).adelete()
        assert await Vendor.filter(id=2).adelete() == 1
    assert await ids(database, "pc_vendor") == [1]
    assert await ids(database, "pc_bill") == [7]


async def test_protected_deep_in_a_cascade_leaves_everything(
    database: Database,
) -> None:
    class Guard(Model, table="pc_guard"):
        id: int = field(primary_key=True)
        member_id: int = foreign_key(
            Member, on_delete=OnDelete.RESTRICT, enforce="python"
        )

    await database.aexecute(
        "CREATE TABLE pc_guard (id INTEGER PRIMARY KEY, member_id INTEGER NOT NULL)"
    )
    await database.aexecute("INSERT INTO pc_guard (id, member_id) VALUES (1, 100)")
    try:
        async with db.atomic():
            with pytest.raises(cascade.ProtectedError):
                await Org.filter(id=1).adelete()
        assert await ids(database, "pc_org") == [1, 2]
        assert await ids(database, "pc_team") == [10, 20]
        assert await ids(database, "pc_member") == [100, 101, 200]
        notes = await database.afetch("SELECT org_id FROM pc_note ORDER BY id")
        assert [r["org_id"] for r in notes] == [1, 2]
    finally:
        Member.__referrers__ = ()


async def test_failure_midway_rolls_the_whole_cascade_back(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = cascade.run_step
    calls: list[str] = []

    async def failing(kind: str, model: type[Model], *rest: Any, **kwargs: Any) -> None:
        calls.append(model.__name__)
        if len(calls) == 2:
            raise RuntimeError("boom")
        await real(kind, model, *rest, **kwargs)

    monkeypatch.setattr(cascade, "run_step", failing)
    async with db.atomic():
        with pytest.raises(RuntimeError, match="boom"):
            await Org.filter(id=1).adelete()
        # even a caller that swallows the error sees the partial work undone
        assert await ids(database, "pc_member") == [100, 101, 200]
    assert len(calls) == 2
    assert await ids(database, "pc_org") == [1, 2]
    assert await ids(database, "pc_team") == [10, 20]


async def test_a_cascade_over_the_row_bound_is_refused(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cascade, "MAX_CASCADE_ROWS", 3)
    async with db.atomic():
        with pytest.raises(cascade.CascadeTooLarge):
            await Org.filter(id=1).adelete()
    assert await ids(database, "pc_org") == [1, 2]
    assert await ids(database, "pc_member") == [100, 101, 200]


async def test_database_enforcement_is_unchanged_by_default(
    database: Database,
) -> None:
    assert Plain.__referrers__ == ()
    meta = next(iter(PlainChild.__dataclass_fields__["plain_id"].metadata.values()))
    assert meta.enforce == "database"
    state = column_state(PlainChild, "plain_id", int, meta)
    assert state["references"]["on_delete"] == "cascade"
    await database.aexecute("INSERT INTO pc_plain (id) VALUES (1)")
    # no transaction is needed and Python touches no child rows
    assert await Plain.filter(id=1).adelete() == 1


def test_python_enforced_keys_migrate_as_no_action() -> None:
    meta = next(iter(Team.__dataclass_fields__["org_id"].metadata.values()))
    state = column_state(Team, "org_id", int, meta)
    assert state["references"]["on_delete"] == "no_action"


def test_soft_deleted_models_are_refused() -> None:
    with pytest.raises(RegistrationError, match="soft_delete"):
        soft_delete()(Org)  # referenced by python-enforced keys
    with pytest.raises(RegistrationError, match="soft_delete"):
        soft_delete()(Team)  # holds one

    class Parent(Model, table="pc_soft_parent"):
        id: int = field(primary_key=True)
        deleted_at: datetime | None = None

    soft_delete()(Parent)
    with pytest.raises(RegistrationError, match="soft-deleted"):

        class Child(Model, table="pc_soft_child"):
            id: int = field(primary_key=True)
            parent_id: int = foreign_key(
                Parent, on_delete=OnDelete.CASCADE, enforce="python"
            )


def test_enforce_takes_database_or_python() -> None:
    with pytest.raises(RegistrationError, match="enforce"):
        foreign_key(Org, on_delete=OnDelete.CASCADE, enforce="soon")  # type: ignore[arg-type]


async def test_generated_crud_delete_cascades_and_declines_the_native_plan(
    tmp_path: Path,
) -> None:
    class OrgOut(Schema):
        id: int
        name: str

    url = f"sqlite://{tmp_path / 'crud.sqlite3'}"
    opened = await Database.connect(url)
    for statement in DDL[:5]:
        await opened.aexecute(statement)
    await opened.aexecute("INSERT INTO pc_org (id, name) VALUES (1, 'a')")
    await opened.aexecute("INSERT INTO pc_team (id, org_id) VALUES (10, 1)")
    opened.close()
    resource = crud(Org, path="/orgs", read=OrgOut, delete=True, public_writes=True)
    app = Hinoki(include=[resource], modules=[DatabaseModule(url)])
    pipeline = Pipeline(app)
    build_server_core(pipeline)
    reasons = dict(
        zip(
            [(b.route.method, b.route.path) for b in pipeline.bindings],
            pipeline.crud_plan_reasons,
            strict=True,
        )
    )
    assert reasons[("DELETE", "/orgs/{item_id}")] == "python_on_delete"
    async with ASGIClient(app) as client:
        assert (await client.delete("/orgs/1")).status == 204
    check = await Database.connect(url)
    try:
        assert await ids(check, "pc_team") == []
    finally:
        check.close()


async def test_sync_handler_cascade_rolls_back_on_root_delete_failure_with_commit_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite://{tmp_path / 'sync-cascade.sqlite3'}"
    opened = await Database.connect(url)
    for statement in DDL[:5]:
        await opened.aexecute(statement)
    await opened.aexecute("INSERT INTO pc_org (id, name) VALUES (1, 'a')")
    await opened.aexecute("INSERT INTO pc_team (id, org_id) VALUES (10, 1)")
    await opened.aexecute("INSERT INTO pc_member (id, team_id) VALUES (100, 10)")
    opened.close()

    real_delete_rows = QuerySet.delete_rows

    async def fail_on_org(self: QuerySet[Any]) -> int:
        if self.model is Org:
            raise RuntimeError("root delete failed")
        return await real_delete_rows(self)

    monkeypatch.setattr(QuerySet, "delete_rows", fail_on_org)

    @http.delete("/sync-org/{org_id}", atomic=True)
    def sync_delete(org_id: int) -> dict[str, str]:
        try:
            Org.filter(id=org_id).delete()
        except RuntimeError as exc:
            raise errors.Conflict("delete failed", commit=True) from exc
        return {}

    app = Hinoki(include=[sync_delete], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        reply = await client.delete("/sync-org/1")
    assert reply.status == 409

    check = await Database.connect(url)
    try:
        assert await ids(check, "pc_org") == [1]
        assert await ids(check, "pc_team") == [10]
        assert await ids(check, "pc_member") == [100]
    finally:
        check.close()


async def test_cascade_deletes_only_collected_root_keys(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run_step = cascade.run_step

    async def mutate_other_org(
        kind: str, model: type[Model], column: str, keys: list[Any], **kwargs: Any
    ) -> None:
        await real_run_step(kind, model, column, keys, **kwargs)
        await database.aexecute("UPDATE pc_org SET name = 'a' WHERE id = 2")

    monkeypatch.setattr(cascade, "run_step", mutate_other_org)
    async with db.atomic():
        assert await Org.filter(name="a").adelete() == 1
    assert await ids(database, "pc_org") == [2]


async def test_inherited_python_enforced_fk_on_concrete_subclass_cascades_and_restricts(
    database: Database,
) -> None:
    class BaseCascade(Model, table="pc_base_cascade"):
        id: int = field(primary_key=True)
        org_id: int = foreign_key(Org, on_delete=OnDelete.CASCADE, enforce="python")

    class SubCascade(BaseCascade, table="pc_sub_cascade"):
        extra: str = ""

    class BaseRestrict(Model, table="pc_base_restrict"):
        id: int = field(primary_key=True)
        vendor_id: int = foreign_key(
            Vendor, on_delete=OnDelete.RESTRICT, enforce="python"
        )

    class SubRestrict(BaseRestrict, table="pc_sub_restrict"):
        extra: str = ""

    await database.aexecute(
        "CREATE TABLE pc_base_cascade (id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE pc_sub_cascade ("
        "id INTEGER PRIMARY KEY, org_id INTEGER NOT NULL, extra TEXT NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE pc_base_restrict ("
        "id INTEGER PRIMARY KEY, vendor_id INTEGER NOT NULL)"
    )
    await database.aexecute(
        "CREATE TABLE pc_sub_restrict ("
        "id INTEGER PRIMARY KEY, vendor_id INTEGER NOT NULL, extra TEXT NOT NULL)"
    )
    await database.aexecute(
        "INSERT INTO pc_sub_cascade (id, org_id, extra) VALUES (1, 1, 'x')"
    )
    await database.aexecute("INSERT INTO pc_vendor (id) VALUES (1)")
    await database.aexecute(
        "INSERT INTO pc_sub_restrict (id, vendor_id, extra) VALUES (1, 1, 'y')"
    )
    try:
        async with db.atomic():
            await Org.filter(id=1).adelete()
        assert await ids(database, "pc_sub_cascade") == []
        async with db.atomic():
            with pytest.raises(cascade.ProtectedError, match=r"SubRestrict\.vendor_id"):
                await Vendor.filter(id=1).adelete()
    finally:
        Org.__referrers__ = tuple(
            r for r in Org.__referrers__ if r.model not in (BaseCascade, SubCascade)
        )
        Vendor.__referrers__ = tuple(
            r
            for r in Vendor.__referrers__
            if r.model not in (BaseRestrict, SubRestrict)
        )


async def test_restrict_allows_cascade_when_restricting_row_is_also_deleted(
    database: Database,
) -> None:
    class Doc(Model, table="pc_doc"):
        id: int = field(primary_key=True)
        org_id: int = foreign_key(Org, on_delete=OnDelete.CASCADE, enforce="python")
        team_id: int = foreign_key(Team, on_delete=OnDelete.RESTRICT, enforce="python")

    await database.aexecute(
        "CREATE TABLE pc_doc (id INTEGER PRIMARY KEY, "
        "org_id INTEGER NOT NULL REFERENCES pc_org(id) ON DELETE NO ACTION, "
        "team_id INTEGER NOT NULL REFERENCES pc_team(id) ON DELETE NO ACTION)"
    )
    await database.aexecute(
        "INSERT INTO pc_doc (id, org_id, team_id) VALUES (1, 1, 10)"
    )
    try:
        async with db.atomic():
            with pytest.raises(cascade.ProtectedError, match=r"Doc\.team_id"):
                await Team.filter(id=10).adelete()
        async with db.atomic():
            assert await Org.filter(id=1).adelete() == 1
        assert await ids(database, "pc_org") == [2]
        assert await ids(database, "pc_team") == [20]
        assert await ids(database, "pc_doc") == []
    finally:
        Org.__referrers__ = tuple(r for r in Org.__referrers__ if r.model is not Doc)
        Team.__referrers__ = tuple(r for r in Team.__referrers__ if r.model is not Doc)


async def test_protected_and_cascade_too_large_translate_to_409_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite://{tmp_path / 'http-409.sqlite3'}"
    opened = await Database.connect(url)
    for statement in DDL:
        await opened.aexecute(statement)
    await opened.aexecute("INSERT INTO pc_vendor (id) VALUES (1)")
    await opened.aexecute("INSERT INTO pc_bill (id, vendor_id) VALUES (7, 1)")
    await opened.aexecute("INSERT INTO pc_org (id, name) VALUES (1, 'a')")
    await opened.aexecute("INSERT INTO pc_team (id, org_id) VALUES (10, 1)")
    opened.close()

    @http.delete("/vendors/{vendor_id}", atomic=True)
    async def delete_vendor(vendor_id: int) -> dict[str, int]:
        return {"deleted": await Vendor.filter(id=vendor_id).adelete()}

    @http.delete("/orgs/{org_id}", atomic=True)
    async def delete_org(org_id: int) -> dict[str, int]:
        return {"deleted": await Org.filter(id=org_id).adelete()}

    app = Hinoki(include=[delete_vendor, delete_org], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        protected = await client.delete("/vendors/1")
        monkeypatch.setattr(cascade, "MAX_CASCADE_ROWS", 1)
        too_large = await client.delete("/orgs/1")
    assert protected.status == 409
    assert protected.body["error"] == "protected"
    assert too_large.status == 409
    assert too_large.body["error"] == "cascade_too_large"


async def test_a_models_own_bound_covers_its_generated_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite://{tmp_path / 'crud-bound.sqlite3'}"
    opened = await Database.connect(url)
    for statement in DDL:
        await opened.aexecute(statement)
    await opened.aexecute("INSERT INTO pc_org (id, name) VALUES (1, 'a')")
    await opened.aexecute("INSERT INTO pc_team (id, org_id) VALUES (10, 1)")
    opened.close()
    monkeypatch.setattr(Org, "__max_cascade_rows__", 1)

    class OrgOut(Schema):
        id: int
        name: str

    app = Hinoki(
        include=[crud(Org, path="/orgs", read=OrgOut, delete=True, public_writes=True)],
        modules=[DatabaseModule(url)],
    )
    async with ASGIClient(app) as client:
        refused = await client.delete("/orgs/1")
    assert refused.status == 409
    assert refused.body["error"] == "cascade_too_large"


async def test_set_null_updates_by_child_primary_key_not_fk_value(
    database: Database,
) -> None:
    await database.aexecute("INSERT INTO pc_org (id, name) VALUES (10, 'x'), (99, 'y')")
    await database.aexecute(
        "INSERT INTO pc_note (id, org_id) VALUES (99, 10), (200, 99)"
    )
    async with db.atomic():
        assert await Org.filter(id=10).adelete() == 1
    notes = await database.afetch(
        "SELECT id, org_id FROM pc_note WHERE id IN (99, 200) ORDER BY id"
    )
    assert [(r["id"], r["org_id"]) for r in notes] == [(99, None), (200, 99)]


async def test_cascade_hard_delete_calls_hard_delete_rows_on_children(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str]] = []
    real_hard = QuerySet.hard_delete_rows
    real_soft = QuerySet.delete_rows

    async def spy_hard(self: QuerySet[Any]) -> int:
        seen.append(("hard", self.model.__name__))
        return await real_hard(self)

    async def spy_soft(self: QuerySet[Any]) -> int:
        seen.append(("soft", self.model.__name__))
        return await real_soft(self)

    monkeypatch.setattr(QuerySet, "hard_delete_rows", spy_hard)
    monkeypatch.setattr(QuerySet, "delete_rows", spy_soft)
    async with db.atomic():
        assert await Org.filter(id=1).ahard_delete() == 1
    assert ("hard", "Member") in seen
    assert ("hard", "Team") in seen
    assert ("hard", "Org") in seen
    assert not any(kind == "soft" for kind, _ in seen)
