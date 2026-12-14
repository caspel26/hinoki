"""Two-phase validation: structural/type binding runs in Phase 1 (422 / 400),
while declared semantic constraints run in Phase 2 on ``Deferred.value()``
after user resolution and row lookup, on both ASGI and Kiso."""

import io
import json
from contextlib import redirect_stdout
from dataclasses import dataclass
from typing import Annotated, Any

import pytest

from hinoki import UNSET, Caller, Hinoki, RouteGroup, Unset, http
from hinoki.auth import Access, BearerAuth
from hinoki.cli.actioninfo import describe_action_detail, render_action_text
from hinoki.cli.routes import describe_validation, list_routes
from hinoki.db import Database, DatabaseModule
from hinoki.errors import (
    APIError,
    InputErrors,
    NotFound,
    ValidationType,
)
from hinoki.orm import Model, field, use_database
from hinoki.orm.migrations import EMPTY, diff, models_of, render, state_of, statements
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Field, Invalid, Schema, field_check
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

LANES = ["asgi", "kiso"]


class BadPayload(APIError):
    status = 400
    code = "022_001"
    message = "Invalid payload."


@dataclass(frozen=True)
class DomainUser:
    id: str


USERS = {"alice-sub": DomainUser("alice"), "bob-sub": DomainUser("bob")}


class TokenAuth(BearerAuth[Any]):
    async def resolve_token(self, token: str) -> Caller[Any] | None:
        sub = {"alice": "alice-sub", "bob": "bob-sub", "nobody": "nobody-sub"}.get(
            token
        )
        return None if sub is None else Caller(sub, None)


def lookup_domain_user(caller: Caller[Any]) -> DomainUser | None:
    return USERS.get(caller.id)


ACCESS = Access(
    auth=TokenAuth(),
    user=lookup_domain_user,
    user_timing="after_binding",
)


class ArchiveItem(Model):
    __tablename__ = "two_phase_archives"
    id: str = field(primary_key=True)
    owner_id: str
    username: str


class ArchiveUpdateIn(Schema):
    username: Annotated[str, Field(min_length=1, max_length=20)] | Unset = UNSET
    password: Annotated[str, Field(min_length=1, max_length=20)] | Unset = UNSET


class ArchiveOut(Schema):
    id: str
    username: str


TWO_PHASE = InputErrors(
    defer=(ValidationType.MIN_LENGTH, ValidationType.MAX_LENGTH),
    deferred=BadPayload,
)


async def send(
    app: Hinoki,
    lane: str,
    method: str,
    target: str,
    *,
    caller_name: str | None = None,
    raw: bytes | None = None,
) -> tuple[int, Any]:
    headers: dict[str, str] = {}
    if caller_name is not None:
        headers["authorization"] = f"Bearer {caller_name}"
    if lane == "asgi":
        path, _, query = target.partition("?")
        async with ASGIClient(app) as client:
            if raw is not None:
                headers["content-type"] = "application/json"
            reply = await client.request(
                method, path, query=query, headers=headers, body=raw or b""
            )
        return reply.status, reply.body
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    try:
        extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        if raw is not None:
            extra += f"content-type: application/json\r\ncontent-length: {len(raw)}\r\n"
        received = await fetch(port, method, target, extra=extra, body=raw or b"")
    finally:
        await worker.stop()
    body = received.json() if received.body else None
    return received.status, body


async def make_db_app(tmp_path: Any) -> tuple[Hinoki, Database]:
    url = f"sqlite://{tmp_path / 'two_phase.sqlite3'}"
    db = await Database.connect(url, max_size=1)
    models = models_of(__name__)
    ops = diff(EMPTY, state_of(models, dialect="sqlite"), dialect="sqlite")
    for stmt in statements(render("init", ops)):
        await db.aexecute(stmt)
    with use_database(db):
        await ArchiveItem.acreate(id="a1", owner_id="alice", username="initial")

    @http.put(
        "/archives/{archive_id}",
        access=ACCESS,
        atomic=True,
        input_errors=TWO_PHASE,
    )
    async def update_archive(
        caller: Caller[DomainUser],
        archive_id: str,
        payload: http.Deferred[ArchiveUpdateIn],
    ) -> ArchiveOut:
        row = await ArchiveItem.filter(id=archive_id, owner_id=caller.user.id).afirst()
        if row is None:
            raise NotFound()
        # Mutate before payload.value() to verify atomic rollback on Phase 2 failure.
        await ArchiveItem.aupdate(id=row.id, username="tentative")
        data = payload.value()
        new_name = row.username if data.username is UNSET else data.username
        updated = await ArchiveItem.aupdate(id=row.id, username=new_name)
        return ArchiveOut(id=updated.id, username=updated.username)

    @http.put(
        "/archives/eager/{archive_id}",
        access=ACCESS,
    )
    async def eager_archive(
        caller: Caller[DomainUser],
        archive_id: str,
        payload: ArchiveUpdateIn,
    ) -> ArchiveOut:
        return ArchiveOut(id=archive_id, username=str(payload.username))

    @http.put(
        "/archives/full-deferred/{archive_id}",
        access=ACCESS,
        input_errors=InputErrors(body=BadPayload),
    )
    async def full_deferred_archive(
        caller: Caller[DomainUser],
        archive_id: str,
        payload: http.Deferred[ArchiveUpdateIn],
    ) -> ArchiveOut:
        row = await ArchiveItem.filter(id=archive_id, owner_id=caller.user.id).afirst()
        if row is None:
            raise NotFound()
        data = payload.value()
        return ArchiveOut(id=row.id, username=str(data.username))

    app = Hinoki(
        include=[update_archive, eager_archive, full_deferred_archive],
        modules=[DatabaseModule(url)],
    )
    return app, db


@pytest.mark.parametrize("lane", LANES)
async def test_nss_case_study_precedence(tmp_path: Any, lane: str) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        numeric = json.dumps({"username": 5}).encode()
        for name in ("alice", "nobody", "bob"):
            status, body = await send(
                app, lane, "PUT", "/archives/a1", caller_name=name, raw=numeric
            )
            assert status == 422, (name, body)
            assert body["error"] == "validation_error"

        blank = json.dumps({"username": ""}).encode()
        assert (
            await send(
                app, lane, "PUT", "/archives/a1", caller_name="nobody", raw=blank
            )
        )[0] == 403
        assert (
            await send(app, lane, "PUT", "/archives/a1", caller_name="bob", raw=blank)
        )[0] == 404
        status, body = await send(
            app, lane, "PUT", "/archives/a1", caller_name="alice", raw=blank
        )
        assert (status, body["error"]) == (400, "022_001")
    finally:
        db.close()


@pytest.mark.parametrize("lane", LANES)
async def test_multiple_errors_partitioned_between_phases(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        mixed = json.dumps({"username": 5, "password": ""}).encode()
        status, body = await send(
            app, lane, "PUT", "/archives/a1", caller_name="nobody", raw=mixed
        )
        assert status == 422
        assert [d["path"] for d in body["details"]] == ["payload.username"]

        both_structural = json.dumps({"username": 5, "password": 6}).encode()
        status, body = await send(
            app, lane, "PUT", "/archives/a1", caller_name="alice", raw=both_structural
        )
        assert status == 422
        assert {d["path"] for d in body["details"]} == {
            "payload.username",
            "payload.password",
        }

        both_semantic = json.dumps({"username": "", "password": ""}).encode()
        assert (
            await send(
                app,
                lane,
                "PUT",
                "/archives/a1",
                caller_name="nobody",
                raw=both_semantic,
            )
        )[0] == 403
        assert (
            await send(
                app, lane, "PUT", "/archives/a1", caller_name="bob", raw=both_semantic
            )
        )[0] == 404
        status, body = await send(
            app, lane, "PUT", "/archives/a1", caller_name="alice", raw=both_semantic
        )
        assert (status, body["error"]) == (400, "022_001")
        assert {d["path"] for d in body["details"]} == {
            "payload.username",
            "payload.password",
        }
    finally:
        db.close()


@pytest.mark.parametrize("lane", LANES)
async def test_malformed_json_empty_body_and_auth_precedence(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        unauth, _ = await send(app, lane, "PUT", "/archives/a1", raw=b"{bad")
        assert unauth == 401

        for name in ("nobody", "bob", "alice"):
            bad_json, body = await send(
                app, lane, "PUT", "/archives/a1", caller_name=name, raw=b"{bad"
            )
            assert (bad_json, body["error"]) == (400, "invalid_json")

            empty, body = await send(
                app, lane, "PUT", "/archives/a1", caller_name=name, raw=b""
            )
            assert (empty, body["error"]) == (400, "missing_body")
    finally:
        db.close()


@pytest.mark.parametrize("lane", LANES)
async def test_transaction_rolls_back_when_phase_two_fails(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        blank = json.dumps({"username": ""}).encode()
        status, _ = await send(
            app, lane, "PUT", "/archives/a1", caller_name="alice", raw=blank
        )
        assert status == 400
        with use_database(db):
            row = await ArchiveItem.aget(id="a1")
        assert row.username == "initial"

        valid = json.dumps({"username": "updated"}).encode()
        status, body = await send(
            app, lane, "PUT", "/archives/a1", caller_name="alice", raw=valid
        )
        assert (status, body) == (200, {"id": "a1", "username": "updated"})
    finally:
        db.close()


async def test_openapi_diagnostics_and_defaults(tmp_path: Any) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        spec = app.openapi()
        op = spec["paths"]["/archives/{archive_id}"]["put"]
        assert "422" in op["responses"]
        assert "400" in op["responses"]
        schema = spec["components"]["schemas"]["ArchiveUpdateIn"]
        assert schema["properties"]["username"]["minLength"] == 1
        assert schema["properties"]["username"]["maxLength"] == 20

        route = next(r for r in app.routes if r.path == "/archives/{archive_id}")
        detail = describe_action_detail(app, route)
        assert detail["validation"] == {
            "body_mode": "two_phase",
            "deferred_types": ["max_length", "min_length"],
            "deferred_error": "BadPayload",
            "precedence": [
                "auth",
                "body_parse",
                "structural_binding",
                "path_query_binding",
                "user_resolution",
                "handler",
                "deferred_validation",
            ],
        }
        text = render_action_text(detail)
        assert "validation:       two_phase" in text
        assert "deferred_types:   max_length, min_length" in text
        assert "deferred_error:   BadPayload" in text
        assert "structural_binding -> path_query_binding -> user_resolution" in text

        buf = io.StringIO()
        ns = type(
            "Args",
            (),
            {"path": "/archives", "method": "PUT", "format": "json", "lanes": False},
        )()
        with redirect_stdout(buf):
            assert list_routes(app, ns) == 0
        routes_json = json.loads(buf.getvalue())
        by_path = {r["path"]: r for r in routes_json}
        assert (
            by_path["/archives/{archive_id}"]["validation"]["body_mode"] == "two_phase"
        )
        assert (
            by_path["/archives/eager/{archive_id}"]["validation"]["body_mode"]
            == "eager"
        )
        assert (
            by_path["/archives/full-deferred/{archive_id}"]["validation"]["body_mode"]
            == "deferred"
        )
    finally:
        db.close()


def test_non_deferable_validation_types_are_rejected() -> None:
    for bad_type in (
        ValidationType.TYPE,
        ValidationType.REQUIRED,
        ValidationType.NULL,
        ValidationType.NUL,
        "key_nul",
        "too_many_errors",
    ):
        with pytest.raises(ValueError, match="structural and cannot be deferred"):
            InputErrors(defer=(bad_type,))
    with pytest.raises(TypeError, match="sequence of ValidationType or str"):
        InputErrors(defer="min_length")
    with pytest.raises(TypeError, match="ValidationType or non-empty str"):
        InputErrors(defer=("",))


@pytest.mark.parametrize("lane", LANES)
async def test_nul_byte_in_short_string_fails_phase_one(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_db_app(tmp_path)
    try:
        nul_payload = json.dumps({"username": "\x00"}).encode()
        for name in ("nobody", "bob", "alice"):
            status, body = await send(
                app, lane, "PUT", "/archives/a1", caller_name=name, raw=nul_payload
            )
            assert status == 422, (name, body)
            assert body["details"][0]["code"] == "nul"
    finally:
        db.close()


class NestedProfile(Schema):
    display_name: Annotated[str, Field(min_length=2)]
    age: int


class NestedUpdateIn(Schema):
    profile: NestedProfile

    @field_check("profile")
    def check_reserved(self, value: NestedProfile) -> None:
        if value.display_name == "reserved":
            raise Invalid("reserved_name", "name is reserved")


@pytest.mark.parametrize("lane", LANES)
async def test_nested_schema_and_field_check_two_phase(lane: str) -> None:
    @http.put(
        "/nested/{item_id}",
        access=ACCESS,
        input_errors=InputErrors(
            defer=(ValidationType.MIN_LENGTH, "reserved_name"),
            deferred=BadPayload,
        ),
    )
    async def update_nested(
        caller: Caller[DomainUser],
        item_id: str,
        payload: http.Deferred[NestedUpdateIn],
    ) -> dict[str, str]:
        if item_id != "owned" or caller.user.id != "alice":
            raise NotFound()
        return {"display_name": payload.value().profile.display_name}

    app = Hinoki(include=[update_nested])

    # Mixed structural + semantic inside nested schema: Phase 1 fails 422 on age only.
    mixed = json.dumps({"profile": {"display_name": "x", "age": "bad"}}).encode()
    status, body = await send(
        app, lane, "PUT", "/nested/missing", caller_name="nobody", raw=mixed
    )
    assert status == 422
    assert [d["path"] for d in body["details"]] == ["payload.profile.age"]

    # Deferred nested min_length & custom field_check: 403/404 before 400.
    for bad_name in ("x", "reserved"):
        raw = json.dumps({"profile": {"display_name": bad_name, "age": 10}}).encode()
        assert (
            await send(app, lane, "PUT", "/nested/owned", caller_name="nobody", raw=raw)
        )[0] == 403
        assert (
            await send(app, lane, "PUT", "/nested/other", caller_name="alice", raw=raw)
        )[0] == 404
        status, body = await send(
            app, lane, "PUT", "/nested/owned", caller_name="alice", raw=raw
        )
        assert (status, body["error"]) == (400, "022_001")


def test_group_inheritance_openapi_and_before_binding_diagnostics() -> None:
    group = RouteGroup("/g", input_errors=TWO_PHASE)

    @group.get("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    @group.post("/eager")
    async def eager(payload: ArchiveUpdateIn) -> dict[str, str]:
        return {"username": str(payload.username)}

    @http.put(
        "/full-def",
        input_errors=InputErrors(deferred=BadPayload),
    )
    async def full_def(
        payload: http.Deferred[ArchiveUpdateIn],
    ) -> dict[str, str]:
        return {"username": str(payload.value().username)}

    before_access = Access(
        auth=TokenAuth(), user=lookup_domain_user, user_timing="before_binding"
    )

    @http.put("/before", access=before_access, input_errors=TWO_PHASE)
    async def before_route(
        caller: Caller[DomainUser], payload: http.Deferred[ArchiveUpdateIn]
    ) -> dict[str, str]:
        return {"username": str(payload.value().username)}

    app = Hinoki(include=[group, full_def, before_route])
    spec = app.openapi()
    assert "400" not in spec["paths"]["/g/ping"]["get"]["responses"]
    assert "400" not in spec["paths"]["/g/eager"]["post"]["responses"]
    assert "422" not in spec["paths"]["/full-def"]["put"]["responses"]
    assert "400" in spec["paths"]["/full-def"]["put"]["responses"]

    ping_route = next(r for r in app.routes if r.path == "/g/ping")
    assert describe_validation(ping_route)["precedence"] == ["handler"]

    before_route_obj = next(r for r in app.routes if r.path == "/before")
    assert describe_validation(before_route_obj)["precedence"] == [
        "auth",
        "user_resolution",
        "body_parse",
        "structural_binding",
        "handler",
        "deferred_validation",
    ]
