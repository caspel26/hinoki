"""``http.Static`` on a real Kiso server: the hostile request table over a
socket, conditional requests, ``HEAD`` framing, access and the host policy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Hinoki, http
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings
from tests.kisoservertest import Received, fetch, open_connection, read_response
from tests.providers import TokenAuth
from tests.statictest import CSS, HOSTILE, JS, SVG_POLICY, build_tree

pytestmark = pytest.mark.runtime


@pytest.fixture
def site(tmp_path: Path) -> Path:
    return build_tree(tmp_path)


@asynccontextmanager
async def serving(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def headers_of(received: Received) -> dict[str, str]:
    return {name.lower(): value for name, value in received.headers}


def static_app(site: Path, **options: Any) -> Hinoki:
    return Hinoki(include=[http.Static("/static", site, **options)])


async def test_hostile_requests_on_a_real_server(site: Path) -> None:
    async with serving(static_app(site)) as port:
        for method, target, status in HOSTILE:
            received = await fetch(port, method, target)
            assert received.status == status, (target, received)
            if status == 200:
                assert received.body == JS
            elif status == 404:
                assert received.json()["error"] == "not_found"
            elif status == 400:
                assert received.json()["error"] == "bad_path_encoding"
            else:
                assert headers_of(received)["allow"] == "GET, HEAD"


async def test_a_file_and_its_validators_on_a_real_server(site: Path) -> None:
    async with serving(static_app(site)) as port:
        full = await fetch(port, "GET", "/static/app.css", "range: bytes=0-1\r\n")
        found = headers_of(full)
        etag = found["etag"]
        again = await fetch(
            port, "GET", "/static/app.css", f"if-none-match: {etag}\r\n"
        )
        star = await fetch(port, "GET", "/static/app.css", "if-none-match: *\r\n")
        svg = await fetch(port, "GET", "/static/img.svg")
    assert full.status == 200
    assert full.body == CSS
    assert found["content-length"] == str(len(CSS))
    assert found["content-type"] == "text/css; charset=utf-8"
    assert found["accept-ranges"] == "none"
    assert found["cache-control"] == "no-cache"
    assert found["x-content-type-options"] == "nosniff"
    assert etag.startswith('W/"')
    for answer in (again, star):
        assert answer.status == 304
        assert answer.body == b""
        assert headers_of(answer)["etag"] == etag
        assert headers_of(answer)["cache-control"] == "no-cache"
    assert headers_of(svg)["content-security-policy"] == SVG_POLICY


async def test_xml_is_sandboxed_on_the_native_lane(site: Path) -> None:
    (site / "feed.xml").write_bytes(b"<feed/>")
    async with serving(static_app(site)) as port:
        xml = await fetch(port, "GET", "/static/feed.xml")
    assert headers_of(xml)["content-type"] == "application/xml"
    assert headers_of(xml)["content-security-policy"] == SVG_POLICY


async def test_head_sends_no_body_and_keeps_the_length(site: Path) -> None:
    """A ``HEAD`` then a ``GET`` on one connection: a stray body after the
    ``HEAD`` head would be read as the start of the second answer."""
    async with serving(static_app(site)) as port:
        reader, writer = await open_connection(port)
        writer.write(
            b"HEAD /static/app.css HTTP/1.1\r\nhost: t\r\n\r\n"
            b"GET /static/sub/x.js HTTP/1.1\r\nhost: t\r\n\r\n"
        )
        head = await read_response(reader, head_only=True)
        get = await read_response(reader)
        writer.write(
            b"GET /static/app.css HTTP/1.1\r\nhost: t\r\nconnection: close\r\n\r\n"
        )
        last = await read_response(reader)
        rest = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    assert head.status == 200
    assert headers_of(head)["content-length"] == str(len(CSS))
    assert (get.status, get.body) == (200, JS)
    assert (last.status, last.body) == (200, CSS)
    assert rest == b""


async def test_access_and_the_host_policy_on_a_real_server(site: Path) -> None:
    access = Access(auth=TokenAuth(), permissions=["posts:write"])
    settings = AppSettings(allowed_hosts=("t",))
    app = Hinoki(
        settings=settings, include=[http.Static("/static", site, access=access)]
    )
    async with serving(app) as port:
        anonymous = await fetch(port, "GET", "/static/app.css")
        editor = await fetch(
            port, "GET", "/static/app.css", "authorization: Bearer editor-token\r\n"
        )
        evil = await fetch(port, "GET", "/static/app.css", host="evil.example")
    assert anonymous.status == 401
    assert (editor.status, editor.body) == (200, CSS)
    assert evil.status == 400
    assert evil.json()["error"] == "disallowed_host"


def cache_controls(received: Received) -> list[str]:
    return [
        value for name, value in received.headers if name.lower() == "cache-control"
    ]


async def test_a_protected_mount_is_cached_privately_on_a_real_server(
    site: Path,
) -> None:
    static = http.Static("/static", site, access=Access(auth=TokenAuth()))
    editor = "authorization: Bearer editor-token\r\n"
    async with serving(Hinoki(include=[static])) as port:
        url = static.url("app.css")
        versioned = await fetch(port, "GET", url, editor)
        plain = await fetch(port, "GET", "/static/app.css", editor)
        etag = f"{editor}if-none-match: {headers_of(plain)['etag']}\r\n"
        kept = await fetch(port, "GET", url, etag)
        revalidated = await fetch(port, "GET", "/static/app.css", etag)
    immutable = ["private, max-age=31536000, immutable"]
    assert (versioned.status, cache_controls(versioned)) == (200, immutable)
    assert (plain.status, cache_controls(plain)) == (200, ["private, no-cache"])
    assert (kept.status, cache_controls(kept)) == (304, immutable)
    assert revalidated.status == 304
    assert cache_controls(revalidated) == ["private, no-cache"]
