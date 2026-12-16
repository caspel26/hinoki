"""BytesRenderer: validation, zero-copy rendering, negotiation, HEAD, OpenAPI, Kiso."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.http import Request
from hinoki.renderers import (
    BytesRenderer,
    JSONRenderer,
    TextRenderer,
    check_renderers,
    is_native_renderer,
    negotiate,
)
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

PDF_BYTES = b"%PDF-1.7\n\x00\xffbinary-body\n%%EOF"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00"


@dataclass
class BinaryBlob:
    body: bytes


class BinarySchema(Schema):
    body: bytes


def test_default_and_normalized_media_type() -> None:
    default = BytesRenderer()
    assert default.media_type == "application/octet-stream"
    assert default.content_type == "application/octet-stream"
    assert is_native_renderer(default)

    pdf = BytesRenderer("Application/PDF")
    assert pdf.media_type == "application/pdf"
    assert pdf.content_type == "application/pdf"
    assert is_native_renderer(pdf)
    assert "media_type" in vars(pdf)
    assert BytesRenderer.media_type == "application/octet-stream"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "pdf",
        "application/",
        "/pdf",
        "application/pdf/extra",
        "*/*",
        "application/*",
        "*/pdf",
        "application/pdf; charset=utf-8",
        "application/pdf ",
        " application/pdf",
        "application/pdf\r\nX-Injected: 1",
        "a/" + "b" * 126,
        123,
    ],
)
def test_invalid_media_type_is_rejected(bad: object) -> None:
    with pytest.raises(ValueError, match="media_type"):
        BytesRenderer(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "json_type",
    [
        "application/json",
        "Application/JSON",
        "text/json",
        "application/vnd.api+json",
        "application/problem+json",
    ],
)
def test_json_like_media_type_requires_explicit_opt_in(json_type: str) -> None:
    with pytest.raises(ValueError, match="allow_json=True"):
        BytesRenderer(json_type)
    allowed = BytesRenderer(json_type, allow_json=True)
    assert allowed.media_type == json_type.lower()
    assert is_native_renderer(allowed)


def test_allow_json_must_be_bool() -> None:
    with pytest.raises(ValueError, match="True or False"):
        BytesRenderer("application/json", allow_json=1)  # type: ignore[arg-type]


def test_check_renderers_accepts_distinct_and_rejects_duplicates() -> None:
    pair = check_renderers([JSONRenderer(), BytesRenderer("application/pdf")])
    assert [r.media_type for r in pair] == ["application/json", "application/pdf"]

    with pytest.raises(ValueError, match="distinct media types"):
        check_renderers(
            [BytesRenderer("application/pdf"), BytesRenderer("Application/PDF")]
        )
    with pytest.raises(ValueError, match="distinct media types"):
        check_renderers(
            [JSONRenderer(), BytesRenderer("application/json", allow_json=True)]
        )


def test_render_avoids_copy_and_accepts_body_objects() -> None:
    renderer = BytesRenderer("application/pdf")
    req: Any = None

    assert renderer.render(PDF_BYTES, req) is PDF_BYTES
    assert renderer.render(bytearray(PDF_BYTES), req) == PDF_BYTES
    assert renderer.render(memoryview(PDF_BYTES), req) == PDF_BYTES

    blob = BinaryBlob(body=PDF_BYTES)
    assert renderer.render(blob, req) is PDF_BYTES

    schema_blob = BinarySchema(body=PDF_BYTES)
    assert renderer.render(schema_blob, req) is PDF_BYTES

    for bad in ("not bytes", 42, None, BinaryBlob(body="str")):  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="BytesRenderer"):
            renderer.render(bad, req)


@http.get("/doc.pdf", renderers=[BytesRenderer("application/pdf")])
async def doc_pdf() -> bytes:
    return PDF_BYTES


@http.get(
    "/invoice/{invoice_id}",
    renderers=[JSONRenderer(), BytesRenderer("application/pdf")],
)
async def invoice(invoice_id: int) -> BinarySchema:
    return BinarySchema(body=PDF_BYTES)


@http.get(
    "/blob",
    renderers=[BytesRenderer("image/png")],
    validate_response=False,
)
async def blob_endpoint() -> BinaryBlob:
    return BinaryBlob(body=PNG_BYTES)


@http.get("/bad-bytes", renderers=[BytesRenderer("application/pdf")])
async def bad_bytes() -> str:
    return "not-bytes"


async def test_asgi_negotiation_406_head_and_body_object() -> None:
    app = Hinoki(include=[doc_pdf, invoice, blob_endpoint, bad_bytes])
    async with ASGIClient(app) as client:
        pdf = await client.get("/doc.pdf", headers={"accept": "application/pdf"})
        assert pdf.status == 200
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.raw == PDF_BYTES

        head = await client.request(
            "HEAD", "/doc.pdf", headers={"accept": "application/pdf"}
        )
        assert head.status == 200
        assert head.raw == b""
        assert head.headers["content-type"] == "application/pdf"
        assert head.headers["content-length"] == str(len(PDF_BYTES))

        refused = await client.get("/doc.pdf", headers={"accept": "text/plain"})
        assert refused.status == 406

        as_pdf = await client.get("/invoice/1", headers={"accept": "application/pdf"})
        assert as_pdf.status == 200
        assert as_pdf.headers["content-type"] == "application/pdf"
        assert as_pdf.headers["vary"] == "accept"
        assert as_pdf.raw == PDF_BYTES

        as_json = await client.get("/invoice/1", headers={"accept": "application/json"})
        assert as_json.status == 200
        assert as_json.headers["content-type"] == "application/json"
        assert as_json.headers["vary"] == "accept"

        head_multi = await client.request(
            "HEAD", "/invoice/1", headers={"accept": "application/pdf"}
        )
        assert head_multi.status == 200
        assert head_multi.raw == b""
        assert head_multi.headers["content-type"] == "application/pdf"
        assert head_multi.headers["content-length"] == str(len(PDF_BYTES))
        assert head_multi.headers["vary"] == "accept"

        png = await client.get("/blob", headers={"accept": "image/*"})
        assert png.status == 200
        assert png.headers["content-type"] == "image/png"
        assert png.raw == PNG_BYTES

        broken = await client.get("/bad-bytes", headers={"accept": "application/pdf"})
        assert broken.status == 500


async def test_app_level_bytes_renderer() -> None:
    @http.get("/raw")
    async def raw() -> bytes:
        return PDF_BYTES

    app = Hinoki(include=[raw], renderers=[BytesRenderer("application/pdf")])
    async with ASGIClient(app) as client:
        ok = await client.get("/raw", headers={"accept": "application/pdf"})
        assert ok.status == 200
        assert ok.headers["content-type"] == "application/pdf"
        assert ok.raw == PDF_BYTES
        nope = await client.get("/raw", headers={"accept": "application/json"})
        assert nope.status == 406


def test_openapi_documents_bytes_renderer_as_binary() -> None:
    app = Hinoki(include=[doc_pdf, invoice])
    spec = app.openapi()

    pdf_content = spec["paths"]["/doc.pdf"]["get"]["responses"]["200"]["content"]
    assert pdf_content == {
        "application/pdf": {"schema": {"type": "string", "format": "binary"}}
    }

    multi_content = spec["paths"]["/invoice/{invoice_id}"]["get"]["responses"]["200"][
        "content"
    ]
    assert multi_content["application/pdf"] == {
        "schema": {"type": "string", "format": "binary"}
    }
    assert multi_content["application/json"]["schema"] == {
        "$ref": "#/components/schemas/BinarySchema"
    }


@http.get(
    "/kiso/pdf/{doc_id}",
    renderers=[JSONRenderer(), BytesRenderer("application/pdf")],
)
async def kiso_pdf(doc_id: int) -> bytes:
    return PDF_BYTES


@http.get(
    "/kiso/request/{doc_id}",
    renderers=[JSONRenderer(), BytesRenderer("application/pdf")],
)
async def kiso_request_pdf(request: Request, doc_id: int) -> bytes:
    return PDF_BYTES


def _recording(lanes: list[str], lane: str, call: Callable[..., Any]) -> Any:
    async def recorded(*args: object, **kwargs: object) -> object:
        lanes.append(lane)
        return await call(*args, **kwargs)

    return recorded


@asynccontextmanager
async def _serving(lanes: list[str]) -> AsyncIterator[int]:
    app = Hinoki(include=[kiso_pdf, kiso_request_pdf])
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=False)
    pipeline = worker.pipeline
    pipeline.handle_native = _recording(lanes, "native", pipeline.handle_native)  # type: ignore[method-assign]
    pipeline.handle_unfinished = _recording(lanes, "python", pipeline.handle_unfinished)  # type: ignore[method-assign]
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_kiso_native_and_python_lanes_get_head_and_406() -> None:
    lanes: list[str] = []
    async with _serving(lanes) as port:
        full = await fetch(port, "GET", "/kiso/pdf/1", "accept: application/pdf\r\n")
        head = await fetch(port, "HEAD", "/kiso/pdf/1", "accept: application/pdf\r\n")
        nope = await fetch(port, "GET", "/kiso/pdf/1", "accept: text/plain\r\n")
        py_lane = await fetch(
            port, "GET", "/kiso/request/1", "accept: application/pdf\r\n"
        )
    assert lanes == ["native", "native", "native", "python"]
    assert full.status == 200
    assert full.header("content-type") == "application/pdf"
    assert full.header("vary") == "accept"
    assert full.body == PDF_BYTES

    assert head.status == 200
    assert head.body == b""
    assert head.header("content-type") == "application/pdf"
    assert head.header("content-length") == str(len(PDF_BYTES))
    assert head.header("vary") == "accept"

    assert nope.status == 406

    assert py_lane.status == 200
    assert py_lane.header("content-type") == "application/pdf"
    assert py_lane.body == PDF_BYTES


def test_negotiate_fast_paths_and_edge_cases() -> None:
    json_r = JSONRenderer()
    text_r = TextRenderer()
    assert negotiate("", ()) is None
    assert negotiate("", (json_r, text_r)) is json_r
    assert negotiate("*/*", (json_r, text_r)) is json_r
    assert negotiate("application/json", (json_r,)) is json_r
    assert negotiate("text/plain", (json_r, text_r)) is text_r
    assert negotiate("*/*;q=0", (json_r,)) is None
    weighted = negotiate("text/plain;q=0.5, application/json;q=0.9", (text_r, json_r))
    assert weighted is json_r
