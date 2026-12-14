"""Tests for actionable RegistrationError messages on route and Mount conflicts."""

from __future__ import annotations

from pathlib import Path

import pytest

from hinoki import API, Hinoki, Mount, RouteGroup, http
from hinoki.errors import RegistrationError
from hinoki.websocket import WebSocket, websocket


def test_duplicate_http_route_names_both_handlers_locations_and_fix() -> None:
    @http.get("/items")
    async def first_items() -> dict[str, str]:
        return {}

    @http.get("/items")
    async def second_items() -> dict[str, str]:
        return {}

    with pytest.raises(RegistrationError) as exc_info:
        Hinoki(include=[first_items, second_items])

    msg = str(exc_info.value)
    assert "GET /items" in msg
    assert "first_items" in msg
    assert "second_items" in msg
    assert "registrationconflicttest.py:" in msg
    assert "Mount(" in msg or "change" in msg.lower()


def test_conflicting_path_param_names_across_mounts() -> None:
    @http.get("/{item_id}")
    async def by_item(item_id: int) -> dict[str, int]:
        return {"id": item_id}

    @http.get("/{other_id}")
    async def by_other(other_id: int) -> dict[str, int]:
        return {"id": other_id}

    with pytest.raises(RegistrationError) as exc_info:
        Hinoki(include=[Mount("/v1", by_item), Mount("/v1", by_other)])

    msg = str(exc_info.value)
    assert "/v1/{item_id}" in msg
    assert "/v1/{other_id}" in msg
    assert "by_item" in msg
    assert "by_other" in msg
    assert "registrationconflicttest.py:" in msg


def test_duplicate_websocket_and_ws_vs_http_get_conflicts() -> None:
    @websocket("/ws")
    async def ws_one(ws: WebSocket) -> None:
        await ws.close()

    @websocket("/ws")
    async def ws_two(ws: WebSocket) -> None:
        await ws.close()

    with pytest.raises(RegistrationError) as ws_dup:
        Hinoki(include=[ws_one, ws_two])

    dup_msg = str(ws_dup.value)
    assert "/ws" in dup_msg
    assert "ws_one" in dup_msg
    assert "ws_two" in dup_msg
    assert "registrationconflicttest.py:" in dup_msg

    @http.get("/ws")
    async def http_ws() -> dict[str, str]:
        return {}

    with pytest.raises(RegistrationError) as ws_http:
        Hinoki(include=[http_ws, ws_one])

    http_msg = str(ws_http.value)
    assert "/ws" in http_msg
    assert "http_ws" in http_msg
    assert "ws_one" in http_msg
    assert "registrationconflicttest.py:" in http_msg


def test_duplicate_operation_id_names_both_routes_and_fix() -> None:
    @http.get("/a", operation_id="list_things")
    async def list_a() -> dict[str, str]:
        return {}

    @http.get("/b", operation_id="list_things")
    async def list_b() -> dict[str, str]:
        return {}

    with pytest.raises(RegistrationError) as exc_info:
        Hinoki(include=[list_a, list_b])

    msg = str(exc_info.value)
    assert "list_things" in msg
    assert "GET /a" in msg
    assert "GET /b" in msg
    assert "list_a" in msg
    assert "list_b" in msg
    assert "registrationconflicttest.py:" in msg
    assert "operation_id=" in msg


def test_shared_qualified_api_action_name_reports_locations_and_fix() -> None:
    def make_api(path: str) -> type[API]:
        class SharedAPI(API, path=path):
            @http.get("/")
            async def index(self) -> dict[str, str]:
                return {}

        return SharedAPI

    first_cls = make_api("/one")
    second_cls = make_api("/two")

    with pytest.raises(RegistrationError) as exc_info:
        Hinoki(include=[first_cls, second_cls])

    msg = str(exc_info.value)
    assert "/one" in msg
    assert "/two" in msg
    assert "registrationconflicttest.py:" in msg
    assert "distinct class name" in msg


def test_routegroup_included_twice_names_prefix_and_fix() -> None:
    group = RouteGroup(prefix="/grp")

    @group.get("/ping")
    async def ping() -> dict[str, str]:
        return {}

    with pytest.raises(RegistrationError) as exc_info:
        Hinoki(include=[Mount("/a", group), Mount("/b", group)])

    msg = str(exc_info.value)
    assert "/grp" in msg
    assert "once" in msg
    assert "RouteGroup" in msg


def test_static_overlap_and_duplicate_static_prefix_report_origin_and_fix(
    tmp_path: Path,
) -> None:
    @http.get("/assets/info")
    async def asset_info() -> dict[str, str]:
        return {}

    static_a = http.Static("/assets", tmp_path)
    static_b = http.Static("/assets", tmp_path)

    with pytest.raises(RegistrationError) as overlap_exc:
        Hinoki(include=[static_a, asset_info])

    overlap_msg = str(overlap_exc.value)
    assert "GET /assets/info" in overlap_msg
    assert "asset_info" in overlap_msg
    assert "/assets" in overlap_msg
    assert "registrationconflicttest.py:" in overlap_msg

    with pytest.raises(RegistrationError) as dup_exc:
        Hinoki(include=[static_a, static_b])

    dup_msg = str(dup_exc.value)
    assert "/assets" in dup_msg
    assert "declared twice" in dup_msg
    assert "prefix" in dup_msg
