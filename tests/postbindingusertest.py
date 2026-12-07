"""Tests for declarative post-binding user resolution via ``Access``."""

from __future__ import annotations

from typing import Any, ClassVar
from uuid import UUID

import pytest

from hinoki import Access, Caller, Hinoki, Schema, http
from hinoki.auth import BearerAuth
from hinoki.http import Request
from hinoki.runtime.laneplan import decide_lanes
from hinoki.runtime.pipeline import Pipeline
from hinoki.testing import ASGIClient


class _ItemPayload(Schema):
    title: str


class _TokenAuth(BearerAuth[Any]):
    _TOKENS: ClassVar[dict[str, Caller[Any]]] = {
        "known": Caller(
            id="sub-known", user=None, permissions=frozenset({"items:write"})
        ),
        "unknown": Caller(
            id="sub-unknown", user=None, permissions=frozenset({"items:write"})
        ),
        "readonly": Caller(
            id="sub-known", user=None, permissions=frozenset({"items:read"})
        ),
    }

    async def resolve_token(self, token: str) -> Caller[Any] | None:
        return self._TOKENS.get(token)


def _build_app(*, user_timing: str = "after_binding") -> tuple[Hinoki, list[str]]:
    calls: list[str] = []
    users = {"sub-known": {"id": "sub-known", "role": "editor"}}

    def resolve_account(caller: Caller[Any]) -> dict[str, str] | None:
        calls.append(caller.id)
        return users.get(caller.id)

    access = Access(
        auth=_TokenAuth(),
        permissions=["items:write"],
        user=resolve_account,
        user_timing=user_timing,  # type: ignore[arg-type]
    )

    @http.post("/items/{item_id}", access=access)
    async def update_item(
        request: Request,
        item_id: UUID,
        body: _ItemPayload,
        caller: Caller[dict[str, str]],
    ) -> dict[str, Any]:
        return {
            "item_id": str(item_id),
            "title": body.title,
            "caller_user": caller.user,
            "request_user": request.user.user,
        }

    return Hinoki(include=[update_item]), calls


def test_access_validates_user_timing() -> None:
    auth = _TokenAuth()
    with pytest.raises(ValueError, match="user_timing='after_binding' requires user="):
        Access(auth=auth, user_timing="after_binding")
    with pytest.raises(ValueError, match="user_timing must be"):
        Access(auth=auth, user=lambda c: c.id, user_timing="later")  # type: ignore[arg-type]


async def test_invalid_path_uuid_returns_422_before_user_resolution() -> None:
    app, calls = _build_app(user_timing="after_binding")
    async with ASGIClient(app) as client:
        reply = await client.post(
            "/items/not-a-uuid",
            headers={"authorization": "Bearer unknown"},
            json={"title": "ok"},
        )
    assert reply.status == 422
    assert calls == []


async def test_invalid_body_returns_422_before_user_resolution() -> None:
    app, calls = _build_app(user_timing="after_binding")
    valid_id = "12345678-1234-5678-1234-567812345678"
    async with ASGIClient(app) as client:
        reply = await client.post(
            f"/items/{valid_id}",
            headers={"authorization": "Bearer unknown"},
            json={"wrong": 1},
        )
    assert reply.status == 422
    assert calls == []


async def test_missing_auth_and_permissions_fail_before_binding() -> None:
    app, calls = _build_app(user_timing="after_binding")
    async with ASGIClient(app) as client:
        unauth = await client.post("/items/not-a-uuid", json={"wrong": 1})
        forbidden = await client.post(
            "/items/not-a-uuid",
            headers={"authorization": "Bearer readonly"},
            json={"wrong": 1},
        )
    assert unauth.status == 401
    assert forbidden.status == 403
    assert calls == []


async def test_valid_inputs_resolve_user_or_return_unknown_user() -> None:
    app, calls = _build_app(user_timing="after_binding")
    valid_id = "12345678-1234-5678-1234-567812345678"
    async with ASGIClient(app) as client:
        missing = await client.post(
            f"/items/{valid_id}",
            headers={"authorization": "Bearer unknown"},
            json={"title": "hello"},
        )
        ok = await client.post(
            f"/items/{valid_id}",
            headers={"authorization": "Bearer known"},
            json={"title": "hello"},
        )
    assert missing.status == 403
    assert missing.body["error"] == "unknown_user"
    assert ok.status == 200
    assert ok.body == {
        "item_id": valid_id,
        "title": "hello",
        "caller_user": {"id": "sub-known", "role": "editor"},
        "request_user": {"id": "sub-known", "role": "editor"},
    }
    assert calls == ["sub-unknown", "sub-known"]


async def test_before_binding_default_resolves_user_before_validation() -> None:
    app, calls = _build_app(user_timing="before_binding")
    async with ASGIClient(app) as client:
        reply = await client.post(
            "/items/not-a-uuid",
            headers={"authorization": "Bearer unknown"},
            json={"wrong": 1},
        )
    assert reply.status == 403
    assert reply.body["error"] == "unknown_user"
    assert calls == ["sub-unknown"]


def test_decide_lane_reports_post_binding_user_blocker() -> None:
    app, _ = _build_app(user_timing="after_binding")
    decisions = decide_lanes(Pipeline(app))
    assert any(
        any(blocker.code == "post_binding_user" for blocker in d.blockers)
        for d in decisions
    )
