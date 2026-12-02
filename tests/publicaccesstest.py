"""``access=Public("reason")``: an explicit, reviewable public action."""

import json

import pytest

from hinoki import API, Access, Hinoki, Public, RouteGroup, Schema, crud, http
from hinoki.__main__ import main
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.errors import RegistrationError
from hinoki.http.request import Request
from hinoki.orm import Model, pk
from hinoki.resources import CrudAccess
from hinoki.rules import Actions, Project, RuleSet
from hinoki.websocket import WebSocket, websocket
from tests.harness import Pool
from tests.providers import TokenAuth

APP = "tests.projects.publicapp:create_app"
RULES = "tests.projects.publicapp:rules"
editor = Access(auth=TokenAuth(), permissions=["posts:write"])
REASON = "discovery is read before sign-in"


def test_public_keeps_access_none_and_records_the_reason() -> None:
    @http.get("/a", access=Public(REASON))
    def a(request: Request) -> dict[str, str]:
        return {}

    app = Hinoki()
    app.include(a)
    (route,) = app.routes
    assert route.access is None
    assert route.access_explicit is True
    assert route.public_reason == REASON


@pytest.mark.parametrize("reason", ["", "   ", "short", "a\nb" * 6, "x" * 201])
def test_a_missing_or_malformed_reason_is_refused(reason: str) -> None:
    with pytest.raises(ValueError, match="reason"):
        Public(reason)


def test_public_is_not_an_access_policy() -> None:
    with pytest.raises(TypeError):
        Access(auth=Public(REASON))  # type: ignore[arg-type]


async def test_public_overrides_a_group_policy_and_others_stay_protected(
    pool: Pool,
) -> None:
    group = RouteGroup("/g", access=editor)

    @group.get("/open", access=Public(REASON))
    def open_one(request: Request) -> dict[str, bool]:
        return {"ok": True}

    @group.get("/closed")
    def closed(request: Request) -> dict[str, bool]:
        return {"ok": True}

    app = Hinoki()
    app.include(group)
    client = await pool.start(app)
    assert (await client.request("GET", "/g/open")).status == 200
    assert (await client.request("GET", "/g/closed")).status == 401
    bad = {"authorization": "Bearer nope"}
    assert (await client.request("GET", "/g/closed", headers=bad)).status == 401
    good = {"authorization": "Bearer editor-token"}
    assert (await client.request("GET", "/g/closed", headers=good)).status == 200


async def test_public_works_on_an_api_class_method(pool: Pool) -> None:
    class Things(API, path="/things"):
        @http.get("/open", access=Public(REASON))
        def open_one(self) -> dict[str, bool]:
            return {"ok": True}

        @http.get("/closed", access=editor)
        def closed(self) -> dict[str, bool]:
            return {"ok": True}

    app = Hinoki()
    app.include(Things)
    client = await pool.start(app)
    assert (await client.request("GET", "/things/open")).status == 200
    assert (await client.request("GET", "/things/closed")).status == 401


def test_check_fails_for_the_bare_route_only_and_lists_the_public_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["check", APP, "--rules", RULES, "--format", "json"])
    document = json.loads(capsys.readouterr().out)
    assert code == 1
    subjects = [d["subject"] for d in document["diagnostics"]]
    assert any(s.endswith("bare") for s in subjects)
    assert not any(s.endswith("info") for s in subjects)
    assert document["public"] == [
        {
            "method": "GET",
            "path": "/info",
            "handler": "tests.projects.publicapp.info",
            "reason": REASON,
        }
    ]


def test_check_text_lists_public_actions_with_their_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["check", APP, "--rules", RULES])
    out = capsys.readouterr().out
    assert "Public actions" in out
    assert "GET /info" in out and REASON in out


def test_routes_json_carries_the_public_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["routes", APP, "--format", "json"]) == 0
    rows = {r["path"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["/info"]["public_reason"] == REASON
    assert rows["/info"]["access"] == "public"
    assert rows["/bare"]["public_reason"] is None
    assert rows["/secret"]["public_reason"] is None


def test_websocket_resolves_public_reason() -> None:
    @websocket("/ws", access=Public(REASON))
    async def ws_handler(ws: WebSocket) -> None:
        pass

    app = Hinoki(include=[ws_handler])
    (route,) = app.websockets
    assert route.access is None
    assert route.access_explicit is True
    assert route.public_reason == REASON


def test_crud_and_crud_access_resolve_public_reason_and_satisfy_rules() -> None:
    class Item(Model, table="pa_item"):
        id: int = pk()
        name: str

    class ItemOut(Schema):
        id: int
        name: str

    class ItemIn(Schema):
        id: int
        name: str

    open_crud = crud(
        Item,
        path="/open-items",
        read=ItemOut,
        create=ItemIn,
        access=Public(REASON),
    )
    mixed_crud = crud(
        Item,
        path="/mixed-items",
        read=ItemOut,
        name="MixedItemCrud",
        access=CrudAccess(default=editor, list=Public(REASON)),
    )
    app = Hinoki(include=[open_crud, mixed_crud])
    by_path = {(r.method, r.path): r for r in app.routes}
    assert by_path[("GET", "/open-items")].access is None
    assert by_path[("GET", "/open-items")].public_reason == REASON
    assert by_path[("POST", "/open-items")].access is None
    assert by_path[("POST", "/open-items")].public_reason == REASON
    assert by_path[("GET", "/mixed-items")].access is None
    assert by_path[("GET", "/mixed-items")].public_reason == REASON
    assert by_path[("GET", "/mixed-items/{item_id}")].access is editor
    assert by_path[("GET", "/mixed-items/{item_id}")].public_reason is None

    rules = RuleSet(Actions.require_access(), Actions.require_permissions())
    assert rules.run(Project(app)) == []


def test_route_group_refuses_public_with_registration_error() -> None:
    with pytest.raises(RegistrationError, match="/bad-group"):
        RouteGroup("/bad-group", access=Public(REASON))  # type: ignore[arg-type]


def test_mcp_endpoint_refuses_public_with_registration_error() -> None:
    @http.get("/tool", access=Public(REASON))
    async def tool() -> dict[str, bool]:
        return {"ok": True}

    app = Hinoki(include=[tool])
    with pytest.raises(RegistrationError, match="/my-mcp"):
        expose_as_mcp(
            app,
            tools=["*.tool"],
            access=Public(REASON),  # type: ignore[arg-type]
            path="/my-mcp",
        )
