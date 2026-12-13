"""405 Allow header preserves registration order with HEAD right after GET."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from hinoki import Hinoki, errors, http
from hinoki.errors import ErrorEvent
from hinoki.http import Response
from hinoki.routing import Found, MethodNotAllowed
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter
from tests.kisoservertest import fetch


def _build_app() -> Hinoki:
    app = Hinoki()

    @http.post("/items")
    async def create_item() -> dict[str, str]:
        return {"ok": "created"}

    @http.get("/items")
    async def list_items() -> dict[str, str]:
        return {"ok": "listed"}

    @http.delete("/items")
    async def clear_items() -> dict[str, str]:
        return {"ok": "cleared"}

    @http.put("/no-head")
    async def put_no_head() -> dict[str, str]:
        return {"ok": "put"}

    @http.get("/no-head", head=False)
    async def get_no_head() -> dict[str, str]:
        return {"ok": "get"}

    @http.delete("/no-get")
    async def del_no_get() -> dict[str, str]:
        return {"ok": "del"}

    @http.post("/no-get")
    async def post_no_get() -> dict[str, str]:
        return {"ok": "post"}

    app.include(
        create_item,
        list_items,
        clear_items,
        put_no_head,
        get_no_head,
        del_no_get,
        post_no_get,
    )
    return app


@asynccontextmanager
async def _kiso(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, host="127.0.0.1", port=0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def _wsgi_allow(adapter: WSGIAdapter, method: str, path: str) -> tuple[int, str]:
    seen: list[tuple[str, list[tuple[str, str]]]] = []
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "wsgi.input": io.BytesIO(b""),
    }
    b"".join(adapter(environ, lambda s, h: seen.append((s, h))))
    status_line, headers = seen[-1]
    hdrs = {k.lower(): v for k, v in headers}
    return int(status_line.split(" ", 1)[0]), hdrs["allow"]


@pytest.mark.asyncio
async def test_allow_order_is_registration_order_on_asgi_wsgi_and_kiso() -> None:
    app = _build_app()
    cases = [
        ("PATCH", "/items", "POST, GET, HEAD, DELETE"),
        ("PATCH", "/no-head", "PUT, GET"),
        ("PATCH", "/no-get", "DELETE, POST"),
    ]

    async with ASGIClient(app) as client:
        for method, path, expected in cases:
            reply = await client.request(method, path)
            assert reply.status == 405
            assert reply.headers["allow"] == expected

    adapter = WSGIAdapter(app)
    try:
        for method, path, expected in cases:
            status, allow = _wsgi_allow(adapter, method, path)
            assert (status, allow) == (405, expected)
    finally:
        adapter.close()

    async with _kiso(app) as port:
        for method, path, expected in cases:
            kiso_reply = await fetch(port, method, path)
            assert kiso_reply.status == 405
            assert kiso_reply.header("allow") == expected


def _route_formatter(event: ErrorEvent) -> Response:
    payload = {
        "status": event.status,
        "route": event.route,
        "allowed": list(event.allowed_methods),
    }
    return Response(
        event.status,
        json.dumps(payload),
        headers=event.headers,
        content_type="application/json",
    )


@pytest.mark.asyncio
async def test_405_error_event_carries_matched_route_and_lookups_agree() -> None:
    app = Hinoki(error_formatter=errors.scoped(_route_formatter, (404, 405)))

    @http.delete("/things/{thing_id}")
    async def delete_thing(thing_id: str) -> dict[str, str]:
        return {"id": thing_id}

    @http.get("/things/{thing_id}")
    async def get_thing(thing_id: str) -> dict[str, str]:
        return {"id": thing_id}

    app.include(delete_thing, get_thing)

    rust_raw = app._router.find("POST", "/things/42")
    py_lookup = app.lookup("POST", "/things/42")
    assert rust_raw == ("method_not_allowed", ["DELETE", "GET"])
    assert isinstance(py_lookup, MethodNotAllowed)
    assert py_lookup.allowed == ["DELETE", "GET", "HEAD"]
    resolved = app.lookup(py_lookup.allowed[0], "/things/42")
    assert isinstance(resolved, Found)
    assert app._routes[resolved.action].path == "/things/{thing_id}"

    async with ASGIClient(app) as client:
        r405 = await client.post("/things/42")
        assert r405.status == 405
        assert r405.body == {
            "status": 405,
            "route": "/things/{thing_id}",
            "allowed": ["DELETE", "GET", "HEAD"],
        }
        r404 = await client.get("/missing")
        assert r404.status == 404
        assert r404.body["route"] is None

    adapter = WSGIAdapter(app)
    try:
        seen: list[tuple[str, list[tuple[str, str]]]] = []
        environ = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": "/things/42",
            "QUERY_STRING": "",
            "wsgi.input": io.BytesIO(b""),
        }
        body = b"".join(adapter(environ, lambda s, h: seen.append((s, h))))
        assert seen[-1][0].startswith("405 ")
        assert json.loads(body) == {
            "status": 405,
            "route": "/things/{thing_id}",
            "allowed": ["DELETE", "GET", "HEAD"],
        }
    finally:
        adapter.close()

    async with _kiso(app) as port:
        k405 = await fetch(port, "POST", "/things/42")
        assert k405.status == 405
        assert json.loads(k405.body) == {
            "status": 405,
            "route": "/things/{thing_id}",
            "allowed": ["DELETE", "GET", "HEAD"],
        }
        k404 = await fetch(port, "GET", "/missing")
        assert k404.status == 404
        assert json.loads(k404.body)["route"] is None
