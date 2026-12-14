"""Declarative database error mappings (``db_errors=``) and ``on_duplicate`` on
handwritten routes, verified on SQLite and PostgreSQL."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hinoki import API, Hinoki, Mount, RouteGroup, Schema, errors, http
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, OnDelete, field, foreign_key, use_database
from hinoki.testing import ASGIClient

POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")

DATABASES = (
    pytest.param(None, "sqlite", id="sqlite"),
    pytest.param(
        POSTGRES_URL,
        "postgres",
        marks=pytest.mark.skipif(
            POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
        ),
        id="postgresql",
    ),
)

DuplicateCode400 = errors.define(
    "DuplicateCode400",
    code="duplicate_code",
    status=400,
    message="That code is already taken.",
)
IntegrityConflict = errors.define(
    "IntegrityConflict",
    code="integrity_conflict",
    status=409,
    message="The operation violates a database constraint.",
)
BadReference = errors.define(
    "BadReference",
    code="bad_reference",
    status=409,
    message="Referenced parent does not exist or is in use.",
)
BadCheck = errors.define(
    "BadCheck",
    code="check_failed",
    status=400,
    message="Value failed a constraint check.",
)


class DbErrParent(Model, table="db_err_parents"):
    id: int = field(primary_key=True)
    code: str = field(unique=True)


class DbErrChild(Model, table="db_err_children"):
    id: int = field(primary_key=True)
    parent_id: int = foreign_key(
        DbErrParent, on_delete=OnDelete.RESTRICT, enforce="python"
    )
    amount: int


class DbErrAudit(Model, table="db_err_audits"):
    id: int = field(primary_key=True)
    note: str


class ParentIn(Schema):
    id: int
    code: str


class ChildIn(Schema):
    id: int
    parent_id: int
    amount: int


class OkOut(Schema):
    ok: bool


def _db_url(url: str | None, tmp_path: Path) -> str:
    return url if url is not None else f"sqlite://{tmp_path / 'dberrors.db'}"


async def _setup_tables(db: Database) -> None:
    await db.aexecute("DROP TABLE IF EXISTS db_err_children")
    await db.aexecute("DROP TABLE IF EXISTS db_err_audits")
    await db.aexecute("DROP TABLE IF EXISTS db_err_parents")
    await db.aexecute(
        "CREATE TABLE db_err_parents ("
        "id INTEGER PRIMARY KEY, "
        "code TEXT NOT NULL UNIQUE)"
    )
    await db.aexecute(
        "CREATE TABLE db_err_children ("
        "id INTEGER PRIMARY KEY, "
        "parent_id INTEGER NOT NULL REFERENCES db_err_parents(id), "
        "amount INTEGER NOT NULL CHECK (amount > 0))"
    )
    await db.aexecute(
        "CREATE TABLE db_err_audits (id INTEGER PRIMARY KEY, note TEXT NOT NULL)"
    )


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_handwritten_route_db_errors_maps_fk_check_unique_and_rolls_back(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)

    mapping = errors.DbErrors(
        unique=DuplicateCode400,
        foreign_key=BadReference,
        check=BadCheck,
        protected=BadReference,
    )

    @http.post("/parents", atomic=True, db_errors=mapping)
    async def create_parent(payload: ParentIn) -> OkOut:
        await DbErrAudit.acreate(id=payload.id, note=f"audit-{payload.code}")
        await DbErrParent.acreate(id=payload.id, code=payload.code)
        return OkOut(ok=True)

    @http.post("/children", atomic=True, db_errors=mapping)
    async def create_child(payload: ChildIn) -> OkOut:
        await DbErrAudit.acreate(id=100 + payload.id, note="child-audit")
        await DbErrChild.acreate(
            id=payload.id, parent_id=payload.parent_id, amount=payload.amount
        )
        return OkOut(ok=True)

    @http.delete("/parents/{parent_id}", atomic=True, db_errors=mapping)
    async def delete_parent(parent_id: int) -> OkOut:
        await DbErrParent.adelete(id=parent_id)
        return OkOut(ok=True)

    db = await Database.connect(db_url)
    await _setup_tables(db)
    app = Hinoki(
        include=[create_parent, create_child, delete_parent],
        modules=[DatabaseModule(url=db_url)],
    )
    try:
        async with ASGIClient(app) as client:
            ok = await client.post("/parents", json={"id": 1, "code": "SECRET-KEY-999"})
            assert ok.status == 200

            dup = await client.post(
                "/parents", json={"id": 2, "code": "SECRET-KEY-999"}
            )
            assert dup.status == 400
            assert dup.body["error"] == "duplicate_code"
            assert "SECRET-KEY-999" not in str(dup.body)
            assert "INSERT" not in str(dup.body)
            with use_database(db):
                assert await DbErrAudit.filter(id=2).aexists() is False

            bad_fk = await client.post(
                "/children", json={"id": 1, "parent_id": 9999, "amount": 5}
            )
            assert bad_fk.status == 409
            assert bad_fk.body["error"] == "bad_reference"
            assert "9999" not in str(bad_fk.body)
            with use_database(db):
                assert await DbErrAudit.filter(id=101).aexists() is False

            bad_chk = await client.post(
                "/children", json={"id": 2, "parent_id": 1, "amount": -5}
            )
            assert bad_chk.status == 400
            assert bad_chk.body["error"] == "check_failed"
            assert "CHECK" not in str(bad_chk.body)
            with use_database(db):
                assert await DbErrAudit.filter(id=102).aexists() is False

            child_ok = await client.post(
                "/children", json={"id": 3, "parent_id": 1, "amount": 10}
            )
            assert child_ok.status == 200

            protected = await client.delete("/parents/1")
            assert protected.status == 409
            assert protected.body["error"] == "bad_reference"
    finally:
        db.close()


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_on_duplicate_helper_chooses_status_and_code_and_rolls_back(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)

    @http.post("/parents-400", atomic=True)
    async def create_400(payload: ParentIn) -> OkOut:
        await DbErrAudit.acreate(id=200 + payload.id, note="dup-400")
        with errors.on_duplicate(DuplicateCode400):
            await DbErrParent.acreate(id=payload.id, code=payload.code)
        return OkOut(ok=True)

    @http.post("/parents-409", atomic=True)
    async def create_409(payload: ParentIn) -> OkOut:
        await DbErrAudit.acreate(id=300 + payload.id, note="dup-409")
        with errors.on_duplicate(
            status=409, code="already_exists", message="Record already exists."
        ):
            await DbErrParent.acreate(id=payload.id, code=payload.code)
        return OkOut(ok=True)

    group = RouteGroup("/grouped", db_errors=errors.DbErrors(foreign_key=409))

    @group.post("/children", atomic=True)
    async def grouped_child(payload: ChildIn) -> OkOut:
        await DbErrChild.acreate(
            id=payload.id, parent_id=payload.parent_id, amount=payload.amount
        )
        return OkOut(ok=True)

    class ParentAPI(API, path="/api-parents", db_errors=errors.DbErrors()):
        @http.post("/", atomic=True)
        async def create(self, payload: ParentIn) -> OkOut:
            await DbErrParent.acreate(id=payload.id, code=payload.code)
            return OkOut(ok=True)

    db = await Database.connect(db_url)
    await _setup_tables(db)
    app = Hinoki(
        include=[create_400, create_409, group, ParentAPI],
        modules=[DatabaseModule(url=db_url)],
    )
    try:
        async with ASGIClient(app) as client:
            assert (
                await client.post("/parents-400", json={"id": 1, "code": "DUP-VALUE"})
            ).status == 200

            r400 = await client.post(
                "/parents-400", json={"id": 2, "code": "DUP-VALUE"}
            )
            assert r400.status == 400
            assert r400.body["error"] == "duplicate_code"
            assert "DUP-VALUE" not in str(r400.body)
            with use_database(db):
                assert await DbErrAudit.filter(id=202).aexists() is False

            r409 = await client.post(
                "/parents-409", json={"id": 3, "code": "DUP-VALUE"}
            )
            assert r409.status == 409
            assert r409.body["error"] == "already_exists"
            assert "DUP-VALUE" not in str(r409.body)
            with use_database(db):
                assert await DbErrAudit.filter(id=303).aexists() is False

            fk_res = await client.post(
                "/grouped/children", json={"id": 1, "parent_id": 8888, "amount": 1}
            )
            assert fk_res.status == 409

            api_dup = await client.post(
                "/api-parents", json={"id": 4, "code": "DUP-VALUE"}
            )
            assert api_dup.status == 409
            assert api_dup.body["error"] == "unique_conflict"
    finally:
        db.close()


@pytest.mark.parametrize(("url", "dialect"), DATABASES)
async def test_db_errors_on_app_mount_not_null_openapi_and_strict_errors(
    url: str | None, dialect: str, tmp_path: Path
) -> None:
    del dialect
    db_url = _db_url(url, tmp_path)

    @http.post("/app-level", atomic=True)
    async def app_level(payload: ChildIn) -> OkOut:
        await DbErrChild.acreate(
            id=payload.id, parent_id=payload.parent_id, amount=payload.amount
        )
        return OkOut(ok=True)

    @http.post("/null-code", atomic=True)
    async def null_code(payload: ParentIn, database: Database) -> OkOut:
        del payload
        await database.aexecute(
            "INSERT INTO db_err_parents (id, code) VALUES (9, NULL)"
        )
        return OkOut(ok=True)

    @http.post("/mounted", atomic=True)
    async def mounted_route(payload: ChildIn) -> OkOut:
        await DbErrChild.acreate(
            id=payload.id, parent_id=payload.parent_id, amount=payload.amount
        )
        return OkOut(ok=True)

    db = await Database.connect(db_url)
    await _setup_tables(db)
    app = Hinoki(
        include=[
            app_level,
            null_code,
            Mount(
                "/v2",
                mounted_route,
                db_errors=errors.DbErrors(foreign_key=BadReference),
            ),
        ],
        modules=[DatabaseModule(url=db_url)],
        db_errors=errors.DbErrors(foreign_key=400, not_null=400),
    )
    try:
        spec = app.openapi()
        assert "400" in spec["paths"]["/app-level"]["post"]["responses"]
        assert "409" in spec["paths"]["/v2/mounted"]["post"]["responses"]

        async with ASGIClient(app, strict_errors=True) as client:
            r_app = await client.post(
                "/app-level", json={"id": 1, "parent_id": 7777, "amount": 1}
            )
            assert r_app.status == 400
            assert r_app.body["error"] == "foreign_key_conflict"

            r_mount = await client.post(
                "/v2/mounted", json={"id": 2, "parent_id": 7777, "amount": 1}
            )
            assert r_mount.status == 409
            assert r_mount.body["error"] == "bad_reference"

            r_null = await client.post("/null-code", json={"id": 9, "code": "ignored"})
            assert r_null.status == 400
            assert r_null.body["error"] == "not_null_conflict"
    finally:
        db.close()


def test_db_errors_and_on_duplicate_validation() -> None:
    CommittingErr = errors.define(
        "CommittingErr", code="committing", status=409, message="x", commit=True
    )
    ServerErr = errors.define("ServerErr", code="srv", status=500, message="x")

    with pytest.raises(TypeError, match="4xx"):
        errors.DbErrors(unique=ServerErr)
    with pytest.raises(TypeError, match="commits"):
        errors.DbErrors(unique=CommittingErr)
    with pytest.raises(ValueError, match="4xx"):
        errors.DbErrors(foreign_key=500)
    with pytest.raises(ValueError, match="4xx"), errors.on_duplicate(status=500):
        pass
    with (
        pytest.raises(TypeError, match="either"),
        errors.on_duplicate(DuplicateCode400, status=409),
    ):
        pass
