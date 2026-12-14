"""Renderer negotiation fallback, declarative RedirectRenderer / on_not_acceptable,
and actionable renderer error messages (ASGI + Kiso + HEAD + OpenAPI)."""

from __future__ import annotations

from typing import Any

import pytest
from openapi_spec_validator import validate

from hinoki import Hinoki, Schema, http, ui
from hinoki.errors import RegistrationError
from hinoki.http import Request
from hinoki.renderers import (
    HTMLRenderer,
    JSONRenderer,
    RedirectRenderer,
    Renderer,
    TextRenderer,
    check_renderers,
)
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch


class ImageDownloadOut(Schema):
    image_id: str
    url: str


# --- Item 7(a): HTMLRenderer / ui.PageRenderer + text/* negotiation ---


async def test_html_renderer_does_not_500_on_text_wildcard_asgi() -> None:
    @http.get("/data", renderers=[JSONRenderer(), HTMLRenderer()])
    async def data() -> dict[str, int]:
        return {"a": 1}

    app = Hinoki(include=[data])
    async with ASGIClient(app) as client:
        for accept in ("text/plain", "text/*", "text/csv", "text/html"):
            reply = await client.get("/data", headers={"accept": accept})
            assert reply.status == 406, (accept, reply.status, reply.raw)
            body = reply.body
            assert body["error"] == "not_acceptable"
            assert "application/json" in body["available"]
            assert "Accept" in body["message"]
            assert "application/json" in body["message"]
            if accept in {"text/*", "text/html"}:
                assert accept in body["message"]

        # When the client also accepts JSON (e.g. browser */*;q=0.8), fall back to JSON.
        fallback = await client.get(
            "/data", headers={"accept": "text/*, application/json;q=0.5"}
        )
        assert fallback.status == 200
        assert fallback.headers["content-type"] == "application/json"
        assert fallback.headers["vary"] == "accept"
        assert fallback.body == {"a": 1}

        browser = await client.get("/data", headers={"accept": "text/html, */*;q=0.8"})
        assert browser.status == 200
        assert browser.headers["content-type"] == "application/json"
        assert browser.body == {"a": 1}


async def test_page_renderer_does_not_500_on_text_wildcard_asgi() -> None:
    pages = ui.PageRenderer()

    @http.get("/item", renderers=[JSONRenderer(), pages])
    async def item() -> dict[str, int]:
        return {"a": 1}

    @http.get("/page", renderers=[JSONRenderer(), pages])
    async def page_route() -> ui.Page:
        return ui.Page(title="Hello")

    app = Hinoki(include=[pages, item, page_route])
    async with ASGIClient(app) as client:
        for accept in ("text/plain", "text/*", "text/csv", "text/html"):
            reply = await client.get("/item", headers={"accept": accept})
            assert reply.status == 406, (accept, reply.status, reply.raw)
            assert reply.body["error"] == "not_acceptable"

        fallback = await client.get("/item", headers={"accept": "text/html, */*;q=0.8"})
        assert fallback.status == 200
        assert fallback.headers["content-type"] == "application/json"
        assert fallback.body == {"a": 1}

        ok_html = await client.get("/page", headers={"accept": "text/*"})
        assert ok_html.status == 200
        assert ok_html.headers["content-type"] == "text/html; charset=utf-8"


async def test_html_renderer_does_not_500_on_text_wildcard_kiso() -> None:
    @http.get("/kiso-data", renderers=[JSONRenderer(), HTMLRenderer()])
    async def kiso_data() -> dict[str, int]:
        return {"a": 1}

    app = Hinoki(include=[kiso_data])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=False)
    port = await worker.start()
    try:
        for accept in ("text/plain", "text/*", "text/csv", "text/html"):
            reply = await fetch(port, "GET", "/kiso-data", f"accept: {accept}\r\n")
            assert reply.status == 406, (accept, reply.status, reply.body)
            assert reply.json()["error"] == "not_acceptable"

        fallback = await fetch(
            port, "GET", "/kiso-data", "accept: text/*, application/json;q=0.5\r\n"
        )
        assert fallback.status == 200
        assert fallback.header("content-type") == "application/json"
        assert fallback.json() == {"a": 1}
    finally:
        await worker.stop()


async def test_text_renderer_also_falls_back_or_406_when_handler_returns_dict() -> None:
    @http.get(
        "/multi",
        renderers=[JSONRenderer(), HTMLRenderer(), TextRenderer()],
    )
    async def multi() -> dict[str, int]:
        return {"a": 1}

    app = Hinoki(include=[multi])
    async with ASGIClient(app) as client:
        for accept in ("text/plain", "text/*", "text/csv", "text/html"):
            reply = await client.get("/multi", headers={"accept": accept})
            assert reply.status == 406


# --- Item 7(b): Declarative redirect on not acceptable / RedirectRenderer ---


def _image_url(value: Any, _request: Request) -> str:
    return str(value.url)


async def test_on_not_acceptable_callable_redirect_asgi_and_head() -> None:
    @http.get(
        "/images/{image_id}/download",
        renderers=[JSONRenderer()],
        on_not_acceptable=RedirectRenderer(
            _image_url,
            status=307,
            headers={"cache-control": "no-store"},
            allow_external=True,
        ),
    )
    async def download(image_id: str) -> ImageDownloadOut:
        return ImageDownloadOut(
            image_id=image_id,
            url=f"https://cdn.example.test/images/{image_id}.png",
        )

    app = Hinoki(include=[download])
    async with ASGIClient(app) as client:
        as_json = await client.get(
            "/images/42/download", headers={"accept": "application/json"}
        )
        assert as_json.status == 200
        assert as_json.body == {
            "image_id": "42",
            "url": "https://cdn.example.test/images/42.png",
        }

        as_png = await client.get(
            "/images/42/download", headers={"accept": "image/png"}
        )
        assert as_png.status == 307
        assert as_png.raw == b""
        assert as_png.headers["location"] == "https://cdn.example.test/images/42.png"
        assert as_png.headers["cache-control"] == "no-store"
        assert as_png.headers["vary"] == "accept"

        head_png = await client.request(
            "HEAD", "/images/42/download", headers={"accept": "image/png"}
        )
        assert head_png.status == 307
        assert head_png.raw == b""
        assert head_png.headers["location"] == "https://cdn.example.test/images/42.png"
        assert head_png.headers["cache-control"] == "no-store"
        assert head_png.headers["vary"] == "accept"


async def test_on_not_acceptable_static_redirect_skips_handler() -> None:
    called = False

    @http.get(
        "/static-redir",
        renderers=[JSONRenderer()],
        on_not_acceptable=http.Redirect("/fallback.html", status=302),
    )
    async def static_redir() -> dict[str, int]:
        nonlocal called
        called = True
        return {"ok": 1}

    app = Hinoki(include=[static_redir])
    async with ASGIClient(app) as client:
        reply = await client.get("/static-redir", headers={"accept": "text/html"})
        assert reply.status == 302
        assert reply.headers["location"] == "/fallback.html"
        assert reply.headers["vary"] == "accept"
        assert reply.raw == b""
        assert not called

        head = await client.request(
            "HEAD", "/static-redir", headers={"accept": "text/html"}
        )
        assert head.status == 302
        assert head.headers["location"] == "/fallback.html"
        assert head.raw == b""
        assert not called


async def test_redirect_renderer_in_renderers_handles_browser_accept() -> None:
    @http.get(
        "/images/{image_id}/view",
        renderers=[
            JSONRenderer(),
            RedirectRenderer(
                _image_url,
                media_type="text/html",
                allow_external=True,
            ),
        ],
    )
    async def view_image(image_id: str) -> ImageDownloadOut:
        return ImageDownloadOut(
            image_id=image_id,
            url=f"https://cdn.example.test/images/{image_id}.png",
        )

    app = Hinoki(include=[view_image])
    async with ASGIClient(app) as client:
        browser = await client.get(
            "/images/7/view",
            headers={"accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        assert browser.status == 307
        assert browser.headers["location"] == "https://cdn.example.test/images/7.png"
        assert browser.headers["vary"] == "accept"
        assert browser.raw == b""

        api = await client.get("/images/7/view", headers={"accept": "application/json"})
        assert api.status == 200
        assert api.body["image_id"] == "7"


async def test_on_not_acceptable_works_on_kiso_get_and_head() -> None:
    @http.get(
        "/kiso/images/{image_id}/download",
        renderers=[JSONRenderer()],
        on_not_acceptable=RedirectRenderer(
            _image_url,
            status=307,
            headers={"x-redir": "yes"},
            allow_external=True,
        ),
    )
    async def kiso_download(image_id: str) -> ImageDownloadOut:
        return ImageDownloadOut(
            image_id=image_id,
            url=f"https://cdn.example.test/images/{image_id}.png",
        )

    app = Hinoki(include=[kiso_download])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=False)
    port = await worker.start()
    try:
        as_json = await fetch(
            port,
            "GET",
            "/kiso/images/9/download",
            "accept: application/json\r\n",
        )
        assert as_json.status == 200
        assert as_json.json()["image_id"] == "9"

        as_png = await fetch(
            port, "GET", "/kiso/images/9/download", "accept: image/png\r\n"
        )
        assert as_png.status == 307
        assert as_png.body == b""
        assert as_png.header("location") == "https://cdn.example.test/images/9.png"
        assert as_png.header("x-redir") == "yes"
        assert as_png.header("vary") == "accept"

        head_png = await fetch(
            port, "HEAD", "/kiso/images/9/download", "accept: image/png\r\n"
        )
        assert head_png.status == 307
        assert head_png.body == b""
        assert head_png.header("location") == "https://cdn.example.test/images/9.png"
        assert head_png.header("x-redir") == "yes"
    finally:
        await worker.stop()


async def test_redirect_renderer_rejects_open_redirects_and_bad_config() -> None:
    with pytest.raises(ValueError, match="relative"):
        RedirectRenderer("https://evil.example/steal")
    with pytest.raises(ValueError, match="relative"):
        RedirectRenderer("//evil.example/steal")
    with pytest.raises(ValueError, match="relative or http"):
        RedirectRenderer("javascript:alert(1)", allow_external=True)
    with pytest.raises(ValueError, match="control"):
        RedirectRenderer("/ok\r\nX-Injected: 1")
    with pytest.raises(ValueError, match="307"):
        RedirectRenderer("/ok", status=200)
    with pytest.raises(ValueError, match="Location"):
        RedirectRenderer("/ok", headers={"Location": "/other"})

    # Runtime open-redirect check when location is computed from user input.
    @http.get(
        "/unsafe",
        renderers=[JSONRenderer()],
        on_not_acceptable=RedirectRenderer(
            lambda _value, req: req.GET.get("next", "/safe")
        ),
    )
    async def unsafe() -> dict[str, int]:
        return {"ok": 1}

    app = Hinoki(include=[unsafe])
    async with ASGIClient(app) as client:
        ok = await client.get(
            "/unsafe", query="next=/local", headers={"accept": "image/png"}
        )
        assert ok.status == 307
        assert ok.headers["location"] == "/local"

        blocked = await client.get(
            "/unsafe",
            query="next=https://evil.example/",
            headers={"accept": "image/png"},
        )
        assert blocked.status == 500
        assert "location" not in blocked.headers


def test_openapi_documents_on_not_acceptable_and_redirect_renderer() -> None:
    @http.get(
        "/img/{image_id}",
        renderers=[JSONRenderer()],
        on_not_acceptable=RedirectRenderer(_image_url, status=307, allow_external=True),
    )
    async def img(image_id: str) -> ImageDownloadOut:
        return ImageDownloadOut(image_id=image_id, url="https://cdn.example/a.png")

    spec = Hinoki(include=[img]).openapi()
    validate(spec)
    responses = spec["paths"]["/img/{image_id}"]["get"]["responses"]
    assert "307" in responses
    assert "Location" in responses["307"]["headers"]


# --- Item 13: Actionable renderer error messages ---


def test_check_renderers_messages_name_offending_value_and_fix() -> None:
    with pytest.raises(ValueError, match="non-empty") as empty_err:
        check_renderers([])
    assert "JSONRenderer()" in str(empty_err.value)

    with pytest.raises(ValueError, match="Renderer instances") as non_inst_err:
        check_renderers([JSONRenderer])  # type: ignore[list-item]
    assert "JSONRenderer" in str(non_inst_err.value)

    with pytest.raises(ValueError, match="media_type") as blank_err:
        check_renderers([Renderer()])
    assert "Renderer" in str(blank_err.value)
    assert "''" in str(blank_err.value)

    with pytest.raises(ValueError, match="distinct media types") as dup_err:
        check_renderers([HTMLRenderer(), ui.PageRenderer()])
    msg = str(dup_err.value)
    assert "text/html" in msg
    assert "HTMLRenderer" in msg
    assert "PageRenderer" in msg


def test_on_not_acceptable_registration_error_message() -> None:
    with pytest.raises(RegistrationError) as err:
        http.get("/bad", on_not_acceptable="/not-a-redirect")(lambda: None)  # type: ignore[arg-type]
    msg = str(err.value)
    assert "on_not_acceptable" in msg
    assert "/not-a-redirect" in msg
    assert "RedirectRenderer" in msg
    assert "Redirect" in msg
