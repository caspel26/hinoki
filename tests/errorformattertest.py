"""Custom error_formatter parity across ASGI and Kiso, plus composite BaseAuth."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Caller, Hinoki, Schema, context, core, crud, db, errors, http
from hinoki.auth import BaseAuth, Credentials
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
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient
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
        await opened.execute(
            "CREATE TABLE parent (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        await opened.execute(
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
