"""Trailing-slash route templates: exact matching on ASGI and native paths."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hinoki import API, Hinoki, Mount, RouteGroup, http
from hinoki.cli import routes as routescli
from hinoki.core import Router
from hinoki.errors import RegistrationError
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core
from hinoki.testing import ASGIClient


@http.get("/login")
def login_bare() -> dict[str, str]:
    return {"variant": "bare"}


@http.post("/login")
def login_bare_post() -> dict[str, str]:
    return {"variant": "bare-post"}


@http.get("/login/")
def login_slash() -> dict[str, str]:
    return {"variant": "slash"}


@http.put("/login/")
def login_slash_put() -> dict[str, str]:
    return {"variant": "slash-put"}


@http.get("/items/{item_id}/")
def item_slash(item_id: str) -> dict[str, str]:
    return {"item_id": item_id}


@http.get("/a/")
def slash_a() -> dict[str, str]:
    return {"path": "/a/"}


def make_app() -> Hinoki:
    return Hinoki(
        include=[
            login_bare,
            login_bare_post,
            login_slash,
            login_slash_put,
            item_slash,
            slash_a,
        ]
    )


async def test_trailing_slash_routes_match_exactly_on_asgi() -> None:
    app = make_app()
    async with ASGIClient(app) as client:
        assert (await client.get("/login")).body == {"variant": "bare"}
        assert (await client.get("/login/")).body == {"variant": "slash"}
        assert (await client.get("/login//")).status == 404

        bare_405 = await client.delete("/login")
        assert bare_405.status == 405
        assert bare_405.headers["allow"] == "GET, HEAD, POST"

        slash_405 = await client.delete("/login/")
        assert slash_405.status == 405
        assert slash_405.headers["allow"] == "GET, HEAD, PUT"

        # HEAD via GET on a trailing-slash route.
        head = await client.request("HEAD", "/login/")
        assert head.status == 200
        assert head.raw == b""

        # Parameter capture on a trailing-slash route.
        captured = await client.get("/items/42/")
        assert captured.status == 200
        assert captured.body == {"item_id": "42"}
        assert (await client.get("/items/42")).status == 404


async def test_percent_encoded_slash_does_not_match_trailing_slash_route() -> None:
    app = make_app()
    asgi = app.asgi()
    status_holder: list[int] = []

    async def startup_receive() -> dict[str, object]:
        return {"type": "lifespan.startup"}

    async def noop_send(_message: dict[str, object]) -> None:
        return None

    await asgi({"type": "lifespan"}, startup_receive, noop_send)

    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            status_holder.append(int(str(message["status"])))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/a/",
        "raw_path": b"/a%2F",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }
    await asgi(scope, receive, send)
    assert status_holder == [404]


def test_trailing_slash_routes_on_native_server_core() -> None:
    app = make_app()
    core = build_server_core(Pipeline(app))
    core.set_ready(True)
    headers = [(b"host", b"testserver")]

    # Bare vs slash resolve to different actions.
    assert core.submit("GET", "/login", b"", headers).early is None
    bare_req = core.drain(1)[0]
    assert core.submit("GET", "/login/", b"", headers).early is None
    slash_req = core.drain(1)[0]
    assert bare_req.action is not None
    assert slash_req.action is not None
    assert bare_req.action != slash_req.action

    # HEAD via GET on trailing-slash route resolves to the slash GET action.
    assert core.submit("HEAD", "/login/", b"", headers).early is None
    head_req = core.drain(1)[0]
    assert head_req.action == slash_req.action

    # Separate 405 Allow lists.
    bare_405 = core.submit("DELETE", "/login", b"", headers).early
    slash_405 = core.submit("DELETE", "/login/", b"", headers).early
    assert bare_405 is not None and bare_405[0] == 405
    assert slash_405 is not None and slash_405[0] == 405
    assert dict(bare_405[1])[b"allow"] == b"GET, HEAD, POST"
    assert dict(slash_405[1])[b"allow"] == b"GET, HEAD, PUT"

    # Double slash and percent-encoded /a%2F are 404.
    double = core.submit("GET", "/login//", b"", headers).early
    assert double is not None and double[0] == 404

    encoded = core.submit("GET", "/a%2F", b"", headers).early
    assert encoded is not None and encoded[0] == 404


def test_openapi_and_hinoki_routes_keep_trailing_slash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app = make_app()
    paths = app.openapi()["paths"]
    assert "/login" in paths
    assert "/login/" in paths
    assert "/items/{item_id}/" in paths

    monkeypatch.setattr(routescli, "build_app", lambda _target: app)
    args = argparse.Namespace(
        target="tests:app",
        path="",
        method="",
        format="text",
        lanes=False,
        color="never",
        output=None,
        check=None,
    )
    assert routescli.run_routes(args) == 0
    out = capsys.readouterr().out
    assert "/login " in out
    assert "/login/" in out
    assert "/items/{item_id}/" in out


def test_invalid_trailing_slash_templates_and_prefixes_are_refused() -> None:
    router = Router()
    with pytest.raises(ValueError, match="invalid path template"):
        router.add("GET", "/login//", 0)
    with pytest.raises(ValueError, match="invalid path template"):
        router.add("GET", "/files/{*p}/", 0)

    with pytest.raises(ValueError, match="does not end"):
        Mount("/admin/", login_bare)
    with pytest.raises(ValueError, match="does not end"):
        RouteGroup("/admin/")
    with pytest.raises(ValueError, match="not end with '/'"):
        type("Bad", (API,), {}, path="/admin/")


def test_static_prefix_conflict_catches_trailing_slash_route(tmp_path: Path) -> None:
    @http.get("/static/")
    def clash() -> str:
        return "no"

    app = Hinoki()
    with pytest.raises(RegistrationError, match=r"http\.Static mount at /static"):
        app.include(http.Static("/static", tmp_path), clash)
