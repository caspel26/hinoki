"""Custom error_formatter parity across ASGI and Kiso, plus composite BaseAuth."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki, Schema, context, core, crud, db, errors, http
from hinoki.auth import BaseAuth, Credentials
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import DatabaseModule, ForeignKeyViolation, UniqueViolation
from hinoki.errors import ErrorEvent
from hinoki.http import Response
from hinoki.modules import ModuleContext
from hinoki.orm import Model, OnDelete, field, foreign_key, pk
from hinoki.pagination import (
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.responses import HTTPError, format_http_error
from hinoki.settings import AppSettings, CorsSettings, ServerSettings
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter
from tests.kisoservertest import fetch

VALID_BEARER = "hdr-ok"
VALID_COOKIE = "ck-ok"


class ItemIn(Schema):
    count: int


class ChildRead(Schema):
    id: int
    parent_id: int
    title: str


class ChildCreate(Schema):
    id: int
    parent_id: int
    title: str


class Parent(Model):
    id: int = pk()
    name: str = field(max_length=50)


class Child(Model):
    id: int = pk()
    parent_id: int = foreign_key(Parent, on_delete=OnDelete.RESTRICT)
    title: str = field(max_length=50, unique=True)


class HeaderOrCookieAuth(BaseAuth[str]):
    """Composite auth: Bearer header first, then cookie, no challenge or CSRF."""

    challenge = None

    async def authenticate(self, credentials: Credentials) -> Caller[str] | None:
        auth = credentials.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth.removeprefix("Bearer ").strip()
            if token == VALID_BEARER:
                return Caller(
                    id="u-hdr", user="u-hdr", permissions=frozenset({"items:read"})
                )
            raise errors.Unauthorized("Invalid bearer token.")
        cookie = core.extract_cookie(credentials.headers.get("cookie", ""), "bff_token")
        if cookie is None:
            return None
        if cookie == VALID_COOKIE:
            return Caller(id="u-ck", user="u-ck", permissions=frozenset())
        raise errors.Unauthorized("Invalid cookie token.")


def custom_formatter(event: ErrorEvent) -> Response | None:
    if event.status == 405:
        return Response(
            405,
            b"<html><body>Method not allowed</body></html>",
            headers={"allow": dict(event.headers).get("allow", "GET")},
            content_type="text/html",
        )
    if event.code == "fallback_default":
        return None
    if event.code == "broken_formatter":
        raise RuntimeError("formatter exploded")
    payload: dict[str, Any] = {
        "error_id": f"APP_{event.status}",
        "error_description": event.message or event.code,
        "code": event.code,
        "rid": event.request_id,
        "method": event.method,
        "path": event.path,
        "route": event.route,
        "query": event.query,
    }
    if event.details is not None:
        payload["error_details"] = event.details
    headers = [(k, v) for k, v in event.headers if k.lower() != "www-authenticate"]
    return Response(
        event.status,
        json.dumps(payload),
        headers=headers,
        content_type="application/json",
    )


def build_app(db_url: str) -> Hinoki:
    class Settings(AppSettings):
        allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "testserver")

    @http.post("/validate")
    async def validate_ep(body: ItemIn) -> dict[str, int]:
        return {"count": body.count}

    @http.post(
        "/protected",
        access=Access(auth=HeaderOrCookieAuth(), permissions=("items:read",)),
    )
    async def protected_ep(caller: Caller[str]) -> dict[str, str]:
        return {"caller": caller.id}

    @http.get("/obj-404")
    async def obj_404() -> dict[str, bool]:
        raise errors.ObjectNotFound("Missing")

    @http.get("/unique-409")
    async def unique_409() -> dict[str, bool]:
        raise UniqueViolation("dup")

    @http.get("/fk-409")
    async def fk_409() -> dict[str, bool]:
        raise ForeignKeyViolation("fk")

    @http.get("/fallback")
    async def fallback_ep() -> dict[str, bool]:
        raise errors.BadRequest("ignored", code="fallback_default")

    @http.get("/broken-fmt")
    async def broken_fmt_ep() -> dict[str, bool]:
        raise errors.BadRequest("broken", code="broken_formatter")

    @http.get("/boom")
    async def boom_ep() -> dict[str, bool]:
        raise RuntimeError("secret internals")

    children_crud = crud(
        Child, path="/children", read=ChildRead, create=ChildCreate, public_writes=True
    )

    app = Hinoki(
        settings=Settings,
        include=[
            validate_ep,
            protected_ep,
            obj_404,
            unique_409,
            fk_409,
            fallback_ep,
            broken_fmt_ep,
            boom_ep,
            children_crud,
        ],
        modules=[DatabaseModule(db_url)],
        error_formatter=custom_formatter,
    )

    @app.error_handler(ForeignKeyViolation)
    def map_fk(_exc: ForeignKeyViolation) -> errors.APIError:
        return errors.Conflict("Referenced by child", code="fk_conflict")

    return app


async def prepare_db(db_url: str) -> None:
    opened = await db.Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        await opened.aexecute(
            "CREATE TABLE child (id INTEGER PRIMARY KEY, parent_id INTEGER "
            "NOT NULL, title TEXT NOT NULL UNIQUE)"
        )
    finally:
        opened.close()


@asynccontextmanager
async def kiso_server(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def test_error_formatter_rejects_invalid_and_async_callables() -> None:
    async def async_fmt(_event: ErrorEvent) -> Response | None:
        return None

    with pytest.raises(TypeError, match="synchronous"):
        Hinoki(error_formatter=async_fmt)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="synchronous"):
        Hinoki(error_formatter=Response)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="synchronous"):
        Hinoki(error_formatter="not-callable")  # type: ignore[arg-type]


async def test_error_formatter_framework_and_crud_errors_asgi(tmp_path: Path) -> None:
    db_url = f"sqlite://{tmp_path / 'errfmt_asgi.sqlite3'}"
    await prepare_db(db_url)
    app = build_app(db_url)
    async with ASGIClient(app, host="localhost") as client:
        r = await client.post(
            "/validate", body=b"{bad", headers={"content-type": "application/json"}
        )
        assert r.status == 400
        assert r.body["error_id"] == "APP_400"
        assert r.body["code"] == "invalid_json"

        r = await client.get("/obj-404", headers={"host": "evil.example"})
        assert r.status == 400
        assert r.body["error_id"] == "APP_400"
        assert r.body["code"] == "disallowed_host"

        r = await client.post("/validate", json={"count": "nope"})
        assert r.status == 422
        assert r.body["error_id"] == "APP_422"
        assert r.body["error_details"][0]["path"] == "body.count"

        r = await client.post("/children", json={"parent_id": "not-int", "title": "a"})
        assert r.status == 422
        assert r.body["error_id"] == "APP_422"

        r = await client.get("/no-such-route", query="foo=bar")
        assert r.status == 404
        assert r.body["error_id"] == "APP_404"
        assert r.body["method"] == "GET"
        assert r.body["path"] == "/no-such-route"
        assert r.body["route"] is None
        assert r.body["query"] == "foo=bar"

        r = await client.delete("/obj-404")
        assert r.status == 405
        assert r.headers["content-type"].startswith("text/html")
        assert "Method not allowed" in r.raw.decode()
        assert "GET" in r.headers["allow"]


async def test_error_formatter_auth_handlers_and_fallbacks_asgi(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_url = f"sqlite://{tmp_path / 'errfmt_auth.sqlite3'}"
    await prepare_db(db_url)
    app = build_app(db_url)
    async with ASGIClient(app, host="localhost") as client:
        r = await client.post("/protected")
        assert r.status == 401
        assert "www-authenticate" not in r.headers
        assert r.body["error_id"] == "APP_401"

        r = await client.post("/protected", headers={"authorization": "Bearer bad"})
        assert r.status == 401
        assert r.body["error_description"] == "Invalid bearer token."

        r = await client.post(
            "/protected", headers={"cookie": f"bff_token={VALID_COOKIE}"}
        )
        assert r.status == 403
        assert r.body["error_id"] == "APP_403"

        r = await client.post(
            "/protected", headers={"authorization": f"Bearer {VALID_BEARER}"}
        )
        assert r.status == 200
        assert r.body == {"caller": "u-hdr"}

        r = await client.get("/obj-404", query="x=1")
        assert r.status == 404
        assert r.body["error_id"] == "APP_404"
        assert r.body["route"] == "/obj-404"
        assert r.body["query"] == "x=1"

        r = await client.get("/unique-409")
        assert r.status == 409
        assert r.body["error_id"] == "APP_409"

        r = await client.get("/fk-409")
        assert r.status == 409
        assert r.body["code"] == "fk_conflict"

        r = await client.get("/boom")
        assert r.status == 500
        assert r.body["error_id"] == "APP_500"
        assert b"secret internals" not in r.raw

        r = await client.get("/fallback")
        assert r.status == 400
        assert r.body["error"] == "fallback_default"

        with caplog.at_level("ERROR"):
            r = await client.get("/broken-fmt")
        assert r.status == 400
        assert r.body["error"] == "broken_formatter"


async def test_error_formatter_kiso_early_and_runtime_parity(tmp_path: Path) -> None:
    app = build_app(f"sqlite://{tmp_path / 'errfmt_kiso.sqlite3'}")
    async with kiso_server(app) as port:
        reply = await fetch(port, "GET", "/no-such-route", host="localhost")
        assert reply.status == 404
        data = json.loads(reply.body)
        assert data["error_id"] == "APP_404"
        assert data["rid"] == reply.header("x-request-id")

        reply = await fetch(port, "DELETE", "/obj-404", host="localhost")
        assert reply.status == 405
        assert reply.header("content-type").startswith("text/html")
        assert "Method not allowed" in reply.body.decode()
        assert "GET" in reply.header("allow")

        reply = await fetch(port, "GET", "/obj-404", host="evil.example")
        assert reply.status == 400
        assert json.loads(reply.body)["error_id"] == "APP_400"

        reply = await fetch(
            port,
            "POST",
            "/validate",
            extra="content-type: application/json\r\ncontent-length: 16\r\n",
            host="localhost",
            body=b'{"count":"nope"}',
        )
        assert reply.status == 422
        assert json.loads(reply.body)["error_id"] == "APP_422"

        reply = await fetch(port, "POST", "/protected", host="localhost")
        assert reply.status == 401
        assert all(k != "www-authenticate" for k, _ in reply.headers)
        assert json.loads(reply.body)["error_id"] == "APP_401"


_CODE_MAP = {"type": "int_parsing", "ge": "greater_than_equal"}


async def test_formatter_installed_at_startup_receives_matched_request_metadata() -> (
    None
):
    def format_metadata(event: ErrorEvent) -> Response:
        body = json.dumps([event.method, event.path, event.route, event.query])
        return Response(event.status, body, content_type="application/json")

    @http.get("/native/{item_id}")
    def lookup(item_id: int) -> dict[str, int]:
        raise errors.ObjectNotFound(f"item {item_id}")

    @http.get("/slow")
    async def slow() -> dict[str, int]:
        await asyncio.sleep(10)
        return {}

    def make_app() -> Hinoki:
        async def startup(_ctx: ModuleContext) -> None:
            app.errors.set_formatter(format_metadata)

        app = Hinoki(
            include=[lookup, slow],
            on_startup=[startup],
            runtime=RuntimeConfig(request_timeout=0.1),
        )
        return app

    async with ASGIClient(make_app()) as client, kiso_server(make_app()) as port:
        cases = [
            ("/native/invalid", "/native/{item_id}", 422),
            ("/native/1", "/native/{item_id}", 404),
            ("/missing", None, 404),
            ("/slow", "/slow", 504),
        ]
        for path, template, status in cases:
            asgi = await client.get(path, query="source=test")
            kiso = await fetch(port, "GET", f"{path}?source=test", host="localhost")
            assert asgi.status == kiso.status == status
            assert (
                asgi.body
                == json.loads(kiso.body)
                == [
                    "GET",
                    path,
                    template,
                    "source=test",
                ]
            )


def _format_404(event: ErrorEvent) -> Response:
    if event.route is None:
        return Response(404, b"<h1>Not Found</h1>", content_type="text/html")
    error_id = "032_001" if event.route == "/users/{user_id}" else "020_001"
    return Response(
        404, json.dumps({"error_id": error_id}), content_type="application/json"
    )


def _porting_formatter(event: ErrorEvent) -> Response | None:
    response: Response | None = None
    if event.status == 404:
        response = _format_404(event)
    elif event.status == 405:
        allow = ", ".join(event.allowed_methods)
        response = Response(
            405,
            b"Method Not Allowed",
            headers={"allow": allow} if allow else (),
            content_type="text/plain",
        )
    elif event.status == 422 and event.details is not None:
        mapped = [
            {"loc": d["path"], "type": _CODE_MAP.get(d["code"], d["code"])}
            for d in event.details
        ]
        response = Response(
            422, json.dumps({"details": mapped}), content_type="application/json"
        )
    return response


def _build_porting_app() -> Hinoki:
    class Settings(AppSettings):
        allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "testserver")

    @http.get("/items/{item_id}")
    async def get_item(item_id: int) -> dict[str, int]:
        raise errors.ObjectNotFound(f"item {item_id}")

    @http.get("/users/{user_id}")
    async def get_user(user_id: int) -> dict[str, int]:
        raise errors.ObjectNotFound(f"user {user_id}")

    @http.get("/paged", pagination=PageNumberPagination(10, 50))
    async def paged(page: PageParams) -> Page[dict[str, int]]:
        return Page([], page.page, page.page_size, 0)

    @http.get("/offset", pagination=LimitOffsetPagination(10, 50))
    async def offset_ep(page: OffsetParams) -> OffsetPage[dict[str, int]]:
        return OffsetPage([], page.limit, page.offset, 0)

    return Hinoki(
        settings=Settings,
        include=[get_item, get_user, paged, offset_ep],
        error_formatter=_porting_formatter,
    )


async def test_porting_style_wire_parity_asgi_and_kiso() -> None:
    asgi_app = _build_porting_app()
    kiso_app = _build_porting_app()
    cases = [
        ("GET", "/missing", "token=secret"),
        ("GET", "/items/42", ""),
        ("GET", "/users/7", ""),
        ("POST", "/items/42", ""),
        ("GET", "/paged", "page=abc"),
        ("GET", "/paged", "page=0"),
        ("GET", "/paged", "page=-1"),
        ("GET", "/offset", "offset=abc"),
        ("GET", "/offset", "offset=-1"),
    ]
    async with (
        ASGIClient(asgi_app, host="localhost") as client,
        kiso_server(kiso_app) as port,
    ):
        for method, path, query in cases:
            asgi_r = await client.request(method, path, query=query)
            target = f"{path}?{query}" if query else path
            kiso_r = await fetch(port, method, target, host="localhost")
            assert kiso_r.status == asgi_r.status
            assert kiso_r.header("content-type") == asgi_r.headers["content-type"]
            assert kiso_r.body == asgi_r.raw
            if asgi_r.status == 405:
                assert kiso_r.header("allow") == asgi_r.headers["allow"]
                assert "GET" in kiso_r.header("allow")

        assert (await client.get("/missing", query="token=secret")).raw == (
            b"<h1>Not Found</h1>"
        )
        assert (await client.get("/items/42")).body == {"error_id": "020_001"}
        assert (await client.get("/users/7")).body == {"error_id": "032_001"}
        assert (await client.get("/paged", query="page=abc")).body == {
            "details": [{"loc": "page", "type": "int_parsing"}]
        }
        assert (await client.get("/paged", query="page=0")).body == {
            "details": [{"loc": "page", "type": "greater_than_equal"}]
        }
        assert (await client.get("/paged", query="page=-1")).body == {
            "details": [{"loc": "page", "type": "greater_than_equal"}]
        }
        assert (await client.get("/offset", query="offset=abc")).body == {
            "details": [{"loc": "offset", "type": "int_parsing"}]
        }
        assert (await client.get("/offset", query="offset=-1")).body == {
            "details": [{"loc": "offset", "type": "greater_than_equal"}]
        }


async def test_request_meta_reset_and_concurrency_isolation() -> None:
    seen: list[tuple[str, str, str | None, str]] = []

    def capture(event: ErrorEvent) -> Response | None:
        seen.append((event.method, event.path, event.route, event.query))
        body = json.dumps(
            {"path": event.path, "route": event.route, "query": event.query}
        )
        return Response(
            event.status,
            body,
            content_type="application/json",
        )

    @http.get("/ok")
    async def ok_ep() -> dict[str, bool]:
        return {"ok": True}

    @http.get("/slow-a/{ident}")
    async def slow_a(ident: str) -> dict[str, str]:
        await asyncio.sleep(0.02)
        raise errors.ObjectNotFound(ident)

    @http.get("/slow-b/{ident}")
    async def slow_b(ident: str) -> dict[str, str]:
        await asyncio.sleep(0.01)
        raise errors.ObjectNotFound(ident)

    @http.get("/boom")
    async def boom_ep() -> dict[str, bool]:
        raise RuntimeError("explode")

    app = Hinoki(include=[ok_ep, slow_a, slow_b, boom_ep], error_formatter=capture)
    async with ASGIClient(app) as client:
        assert (await client.get("/ok")).status == 200
        assert context.request_meta.get() == ("", "", None, "")

        r_a, r_b = await asyncio.gather(
            client.get("/slow-a/one", query="who=alpha"),
            client.get("/slow-b/two", query="who=beta"),
        )
        assert r_a.body == {
            "path": "/slow-a/one",
            "route": "/slow-a/{ident}",
            "query": "who=alpha",
        }
        assert r_b.body == {
            "path": "/slow-b/two",
            "route": "/slow-b/{ident}",
            "query": "who=beta",
        }
        assert context.request_meta.get() == ("", "", None, "")

        r_500 = await client.get("/boom", query="secret=topsecret")
        assert r_500.status == 500
        assert context.request_meta.get() == ("", "", None, "")
    assert len(seen) == 3


async def test_sensitive_query_not_leaked_in_default_responses_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    @http.get("/boom")
    async def boom_ep() -> dict[str, bool]:
        raise RuntimeError("boom")

    app = Hinoki(include=[boom_ep])
    with caplog.at_level("ERROR", logger="hinoki.runtime"):
        async with ASGIClient(app) as client:
            r_500 = await client.get("/boom", query="secret=topsecret123")
            assert r_500.status == 500
            assert b"topsecret123" not in r_500.raw

            r_404 = await client.get("/missing", query="secret=topsecret123")
            assert r_404.status == 404
            assert b"topsecret123" not in r_404.raw

    assert "topsecret123" not in caplog.text


def test_formatter_revalidates_mutated_responses_and_sanitizes_logs(
    caplog: Any,
) -> None:
    sensitive_value = "formatter-sensitive-value"
    err = HTTPError(400, "bad_request")
    responses = []
    for attribute, value in (
        ("status", 99),
        ("body", "not bytes"),
        ("headers", [(b"content-length", b"1")]),
        ("headers", [(b"content-type", b"a"), (b"Content-Type", b"b")]),
    ):
        response = Response(400)
        setattr(response, attribute, value)
        responses.append(response)

    def check(response: Response) -> None:
        def mutated(_event: ErrorEvent) -> Response:
            return response

        assert format_http_error(err, mutated) is err.response

    responses.append(http.Stream([b"chunk"]))
    for response in responses:
        check(response)

    def broken(event: ErrorEvent) -> Response:
        raise ValueError(sensitive_value)

    assert format_http_error(err, broken) is err.response
    assert sensitive_value not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_formatter_preserves_cookies_and_method_allow() -> None:
    err = HTTPError(405, "method_not_allowed", [(b"allow", b"GET, HEAD")])
    result = format_http_error(
        err,
        lambda _event: Response(
            405, headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")]
        ),
    )
    assert result.headers == [
        (b"set-cookie", b"a=1"),
        (b"set-cookie", b"b=2"),
        (b"allow", b"GET, HEAD"),
    ]


async def test_kiso_formatter_uses_startup_state_and_probe_metadata() -> None:
    state = {"ready": False}
    calls: list[bool] = []

    def formatter(event: ErrorEvent) -> Response:
        calls.append(state["ready"])
        return Response(
            event.status,
            json.dumps(
                [
                    state["ready"],
                    event.method,
                    event.path,
                    event.query,
                    event.allowed_methods,
                ]
            ),
            headers={"x-correlation": event.request_id},
            content_type="application/json",
        )

    async def startup(_ctx: ModuleContext) -> None:
        state["ready"] = True

    app = Hinoki(startup_url="/health", error_formatter=formatter, on_startup=[startup])
    async with kiso_server(app) as port:
        assert calls and all(calls)
        probe = await fetch(port, "POST", "/health?source=test", host="localhost")
        assert probe.status == 405
        assert json.loads(probe.body) == [
            True,
            "POST",
            "/health",
            "source=test",
            ["GET", "HEAD"],
        ]
        assert probe.header("allow") == "GET, HEAD"


async def test_kiso_early_formatter_header_uses_request_id() -> None:
    def formatter(event: ErrorEvent) -> Response:
        return Response(
            event.status,
            headers={"x-correlation": f"{event.request_id}/{event.request_id}"},
        )

    app = Hinoki(runtime=RuntimeConfig(max_query_bytes=1), error_formatter=formatter)
    async with kiso_server(app) as port:
        reply = await fetch(port, "GET", "/?q=1", host="localhost")
        assert reply.status == 414
        request_id = reply.header("x-request-id")
        assert reply.header("x-correlation") == f"{request_id}/{request_id}"


def twice_formatter(event: ErrorEvent) -> Response:
    return Response(
        event.status,
        json.dumps({"id": event.request_id, "trace": {"request": event.request_id}}),
        content_type="application/json",
    )


async def test_kiso_early_formatter_body_may_repeat_the_request_id() -> None:
    app = Hinoki(
        runtime=RuntimeConfig(max_query_bytes=1), error_formatter=twice_formatter
    )
    async with kiso_server(app) as port:
        reply = await fetch(port, "GET", "/?q=1", host="localhost")
        assert reply.status == 414
        request_id = reply.header("x-request-id")
        assert json.loads(reply.body) == {
            "id": request_id,
            "trace": {"request": request_id},
        }


async def test_kiso_refuses_a_body_with_too_many_request_ids() -> None:
    def formatter(event: ErrorEvent) -> Response:
        return Response(event.status, event.request_id * 65)

    worker = KisoWorker(Hinoki(error_formatter=formatter), "127.0.0.1", 0)
    with pytest.raises(ValueError, match="65 request ids, at most 64"):
        await worker.start()


class ProbeTokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", b"k" * 32),)


@http.get("/claimed", access=Access(ProbeTokens(), permissions=["probe:read"]))
async def claimed() -> dict[str, str]:
    return {}


@http.websocket("/socket")
async def echo_socket(socket: http.WebSocket) -> None:
    await socket.send_text("hi")


def meta_formatter(event: ErrorEvent) -> Response:
    return Response(
        event.status,
        json.dumps([event.code, event.method, event.path, event.query]),
        content_type="application/json",
    )


def meta_app() -> Hinoki:
    return Hinoki(
        include=[claimed, echo_socket],
        settings=AppSettings(
            allowed_hosts=("localhost",),
            cors=CorsSettings(origins=("https://ui.example",)),
        ),
        runtime=RuntimeConfig(max_query_bytes=64, max_header_bytes=512),
        startup_url="/started",
        error_formatter=meta_formatter,
    )


def unscoped_token() -> str:
    claims = {"sub": "probe", "exp": 4_102_444_800}
    key = (None, "HS256", b"k" * 32, False)
    return core.jwt_encode(core.encode_json(claims), key)


async def raw_answer(port: int, target: str, *lines: str) -> list[str]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    method, path = target.split(" ")
    head = "".join(f"{line}\r\n" for line in lines)
    writer.write(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode())
    top = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    length = int(top.lower().split(b"content-length:")[1].split(b"\r\n")[0])
    body = await asyncio.wait_for(reader.readexactly(length), 5)
    writer.close()
    return list(json.loads(body))


HOST = "host: localhost"
PRERENDERED = [
    ("bad_host", "GET /claimed?q=1", [HOST, HOST]),
    ("disallowed_host", "GET /claimed?q=1", ["host: evil.example"]),
    (
        "cors_origin_denied",
        "OPTIONS /claimed?q=1",
        [HOST, "origin: https://no.example", "access-control-request-method: GET"],
    ),
    ("uri_too_long", "GET /claimed?q=" + "1" * 80, [HOST]),
    ("headers_too_large", "GET /claimed?q=1", [HOST, "x-big: " + "a" * 600]),
    ("upgrade_required", "GET /socket?q=1", [HOST]),
    (
        "bad_upgrade",
        "GET /socket?q=1",
        [
            HOST,
            "connection: upgrade",
            "upgrade: websocket",
            "sec-websocket-version: 13",
        ],
    ),
    ("not_acceptable", "GET /started?q=1", [HOST, "accept: text/html"]),
    ("invalid_query", "GET /started?q=%FF", [HOST]),
]


async def test_kiso_prerendered_answers_carry_no_request_path() -> None:
    """The documented list, pinned so that a change to it is deliberate."""
    worker = KisoWorker(meta_app(), "127.0.0.1", 0)
    port = await worker.start()
    try:
        for code, target, lines in PRERENDERED:
            sent = [line.replace("TOKEN", unscoped_token()) for line in lines]
            assert await raw_answer(port, target, *sent) == [code, "", "", ""], code
        for code, lines in (
            ("unauthorized", [HOST]),
            ("forbidden", [HOST, f"authorization: Bearer {unscoped_token()}"]),
        ):  # a covered refusal of a claims route is built for its request
            answer = await raw_answer(port, "GET /claimed?q=1", *lines)
            assert answer == [code, "GET", "/claimed", "q=1"]
        worker.core.set_ready(False)  # as while the worker shuts down
        draining = await raw_answer(port, "GET /claimed?q=1", HOST)
        assert draining == ["not_ready", "", "", ""]
        worker.core.set_ready(True)
        for target, code in (
            ("GET /nowhere?q=1", "not_found"),
            ("POST /claimed?q=1", "method_not_allowed"),
            ("POST /started?q=1", "method_not_allowed"),
        ):
            method, rest = target.split(" ")
            path, query = rest.split("?")
            answer = await raw_answer(port, target, HOST, "content-length: 0")
            assert answer == [code, method, path, query]
    finally:
        await worker.stop()


@pytest.mark.parametrize(
    ("host", "code"),
    [("localhost", "unauthorized"), ("evil.example", "disallowed_host")],
)
async def test_asgi_early_answers_carry_the_request(host: str, code: str) -> None:
    async with ASGIClient(meta_app()) as client:
        answer = await client.get("/claimed", query="q=1", headers={"host": host})
        assert answer.body == [code, "GET", "/claimed", "q=1"]


@pytest.mark.parametrize(
    ("content_type", "written"),
    [
        ("text/html", "&quot;&gt;&lt;svg/onload=alert(1)&gt;&#x27;&amp;"),
        ("application/problem+json", "\\\"><svg/onload=alert(1)>'&"),
    ],
)
async def test_kiso_escapes_a_trusted_request_id_for_the_body_type(
    content_type: str, written: str
) -> None:
    def formatter(event: ErrorEvent) -> Response:
        body = f'"{event.request_id}"'
        return Response(event.status, body, content_type=content_type)

    app = Hinoki(
        settings=AppSettings(
            allowed_hosts=("localhost",),
            server=ServerSettings(
                trusted_proxies=("127.0.0.1/32",), trust_request_id=True
            ),
        ),
        error_formatter=formatter,
    )
    sent = "\"><svg/onload=alert(1)>'&"
    async with kiso_server(app) as port:
        extra = f"x-request-id: {sent}\r\n"
        reply = await fetch(port, "GET", "/", extra, host="evil.example")
        assert reply.status == 400
        assert reply.header("x-request-id") == sent
        assert reply.body.decode() == f'"{written}"'


def test_wsgi_adapter_refusals_keep_their_fixed_bodies() -> None:
    adapter = WSGIAdapter(Hinoki(error_formatter=meta_formatter))
    seen: list[tuple[str, list[tuple[str, str]]]] = []
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/",
        "CONTENT_LENGTH": "many",
        "wsgi.input": io.BytesIO(b""),
    }
    try:
        body = b"".join(adapter(environ, lambda s, h: seen.append((s, h))))
    finally:
        adapter.close()
    assert seen == [("400 Bad Request", [("content-type", "application/json")])]
    assert json.loads(body)["error"] == "bad_content_length"


async def test_request_meta_skipped_when_no_error_formatter() -> None:
    seen_inside: list[tuple[str, str, str | None, str]] = []

    @http.get("/no-fmt")
    async def no_fmt() -> dict[str, bool]:
        seen_inside.append(context.request_meta.get())
        return {"ok": True}

    app = Hinoki(include=[no_fmt])
    async with ASGIClient(app) as client:
        res = await client.get("/no-fmt", query="x=1")
        assert res.status == 200
    assert seen_inside == [("", "", None, "")]
    assert context.request_meta.get() == ("", "", None, "")
