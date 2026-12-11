"""The native static lane on Kiso: it answers a public mount without Python and
gives the same answers as the Python lane; anything that needs Python keeps it."""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Hinoki, core, http
from hinoki.errors import ErrorEvent
from hinoki.http import Middleware, MiddlewareRequest, Next, Response
from hinoki.http.static import Static
from hinoki.ratelimit import RateLimitContext
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import static_blockers, static_mounts_of
from hinoki.settings import AppSettings, CompressionSettings, CorsSettings
from tests.kisoservertest import Received, fetch
from tests.providers import TokenAuth
from tests.statictest import CSS, HOSTILE, build_tree

pytestmark = pytest.mark.runtime


def keep_default(event: ErrorEvent) -> Response | None:
    """An application formatter that keeps every default answer."""
    return None


class Passing(Middleware):
    """Changes nothing; its presence alone keeps the route on Python."""

    async def __call__(self, request: MiddlewareRequest, call_next: Next) -> Response:
        return await call_next()


@pytest.fixture
def site(tmp_path: Path) -> Path:
    return build_tree(tmp_path)


@pytest.fixture
def answered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tails the Python lane answered."""
    seen: list[str] = []
    original = Static.answer

    async def spy(self: Static, request: Any, path: str) -> Any:
        seen.append(path)
        return await original(self, request, path)

    monkeypatch.setattr(Static, "answer", spy)
    return seen


@asynccontextmanager
async def serving(app: Hinoki, **options: Any) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0, **options)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def comparable(received: Received) -> tuple[int, dict[str, str], bytes]:
    """Status, headers and body, the request id and date aside."""
    every = {name.lower(): value for name, value in received.headers}
    rid = every.pop("x-request-id", "")
    every.pop("date", None)
    body = received.body.replace(rid.encode(), b"<id>") if rid else received.body
    return received.status, every, body


async def both_lanes(
    site: Path, requests: list[tuple[str, str, str]]
) -> list[tuple[Any, Any]]:
    """Each ``(method, target, extra headers)`` on a native app and on the same
    app kept on Python by a middleware that changes nothing."""
    native_app = Hinoki(include=[http.Static("/static", site)])
    python_app = Hinoki(middleware=[Passing()], include=[http.Static("/static", site)])
    found: list[tuple[Any, Any]] = []
    async with serving(native_app) as native, serving(python_app) as python:
        for method, target, extra in requests:
            first = await fetch(native, method, target, extra)
            second = await fetch(python, method, target, extra)
            found.append((comparable(first), comparable(second)))
    return found


async def test_the_lanes_answer_the_hostile_table_alike(
    site: Path, answered: list[str]
) -> None:
    rows = [(method, target, "") for method, target, _ in HOSTILE]
    for (native, python), (_, target, _) in zip(
        await both_lanes(site, rows), rows, strict=True
    ):
        assert native == python, target
    # The Python app ran its handler once for each of the 22 rows the router
    # matches (not //etc, /static, /static/, /static/sub/, the 400 and the 405);
    # the native app never did, or there would be twice as many.
    assert {"sub/x.js", "../app.py", ".env", "APP.CSS"} <= set(answered)
    assert len(answered) == 22


async def test_the_lanes_answer_validators_alike(site: Path) -> None:
    token = core.StaticManifest(site).token("app.css")
    etag = f'W/"{token}"'
    rows = [
        ("GET", "/static/app.css", ""),
        ("HEAD", "/static/app.css", ""),
        ("GET", "/static/img.svg", ""),
        ("GET", "/static/app.css", "range: bytes=0-1\r\n"),
        ("GET", "/static/app.css", f"if-none-match: {etag}\r\n"),
        ("HEAD", "/static/app.css", f"if-none-match: {etag}\r\n"),
        ("GET", "/static/app.css", "if-none-match: *\r\n"),
        ("GET", "/static/app.css", f'if-none-match: W/"x", "{token}"\r\n'),
        ("GET", "/static/app.css", 'if-none-match: W/"x"\r\n'),
        ("GET", "/static/app.css", "if-none-match: a\r\nif-none-match: *\r\n"),
        ("GET", "/static/app.css", "if-modified-since: garbage\r\n"),
        (
            "GET",
            "/static/app.css",
            "if-modified-since: Fri, 31 Dec 9999 23:59:59 GMT\r\n",
        ),
        ("GET", f"/static/app.css?v={token}", ""),
        ("GET", f"/static/app.css?v=old&v={token}", ""),
        ("GET", "/static/app.css?v=old", ""),
        ("GET", "/static/app.css?v=%zz", ""),
        ("GET", "/static/sub%2Fx.js", ""),
    ]
    for (native, python), (method, target, extra) in zip(
        await both_lanes(site, rows), rows, strict=True
    ):
        assert native == python, (method, target, extra)
    statuses = [native[0] for native, _ in await both_lanes(site, rows[:9])]
    assert statuses == [200, 200, 200, 200, 304, 304, 304, 304, 200]


async def test_the_lanes_send_the_same_cors_headers(site: Path) -> None:
    cors = CorsSettings(origins=("https://app.example",), expose_headers=("etag",))
    settings = AppSettings(cors=cors)
    native_app = Hinoki(settings=settings, include=[http.Static("/static", site)])
    python_app = Hinoki(
        settings=settings,
        middleware=[Passing()],
        include=[http.Static("/static", site)],
    )
    origins = ("https://app.example", "https://evil.example")
    async with serving(native_app) as native, serving(python_app) as python:
        for origin in origins:
            extra = f"origin: {origin}\r\n"
            first = await fetch(native, "GET", "/static/app.css", extra)
            second = await fetch(python, "GET", "/static/app.css", extra)
            assert comparable(first) == comparable(second), origin
            allowed = dict(first.headers).get("access-control-allow-origin")
            assert allowed == (origin if origin == origins[0] else None)


async def test_a_public_mount_never_reaches_python(
    site: Path, answered: list[str]
) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    async with serving(app) as port:
        found = await fetch(port, "GET", "/static/app.css")
        missing = await fetch(port, "GET", "/static/nothing.css")
    assert (found.status, found.body) == (200, CSS)
    assert missing.status == 404
    assert answered == []


@pytest.mark.parametrize("gate", ["access", "middleware", "formatter"])
async def test_a_closed_gate_keeps_the_python_lane(
    site: Path, answered: list[str], gate: str
) -> None:
    options: dict[str, Any] = {}
    static = http.Static(
        "/static",
        site,
        access=Access(auth=TokenAuth()) if gate == "access" else None,
    )
    if gate == "middleware":
        options["middleware"] = [Passing()]
    if gate == "formatter":
        options["error_formatter"] = keep_default
    app = Hinoki(include=[static], **options)
    app.asgi()
    assert static_mounts_of(Pipeline(app)) == []
    async with serving(app) as port:
        found = await fetch(
            port, "GET", "/static/app.css", "authorization: Bearer reader-token\r\n"
        )
    assert (found.status, found.body) == (200, CSS)
    assert answered == ["app.css"]


class Unlimited:
    """A rate limit that admits everyone."""

    def check(self, context: RateLimitContext) -> None:
        return None


def test_a_rate_limited_static_route_would_keep_python(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    pipeline = Pipeline(app)
    (binding,) = pipeline.bindings
    limited = dataclasses.replace(
        binding,
        route=dataclasses.replace(binding.route, rate_limit=Unlimited()),
    )
    assert static_blockers(binding, pipeline) == []
    assert static_blockers(limited, pipeline) == [("rate_limit", "")]


async def test_a_file_changed_after_startup_is_served_as_it_is(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    async with serving(app) as port:
        (site / "app.css").write_bytes(CSS * 2)
        grown = await fetch(port, "GET", "/static/app.css")
        (site / "app.css").unlink()
        gone = await fetch(port, "GET", "/static/app.css")
        if hasattr(os, "symlink"):
            os.symlink(site.parent / "secret", site / "app.css")
            swapped = await fetch(port, "GET", "/static/app.css")
            assert swapped.status == 404  # O_NOFOLLOW refuses the new link
    assert (grown.status, grown.body) == (200, CSS * 2)
    assert dict(grown.headers)["content-length"] == str(len(CSS) * 2)
    assert gone.status == 404
    assert gone.json()["error"] == "not_found"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symbolic links")
@pytest.mark.parametrize("lane", ["native", "python"])
async def test_a_directory_swapped_for_a_link_after_startup_is_not_followed(
    site: Path, lane: str
) -> None:
    elsewhere = site.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x.js").write_bytes(b"stolen()")
    middleware = [Passing()] if lane == "python" else []
    app = Hinoki(middleware=middleware, include=[http.Static("/static", site)])
    async with serving(app) as port:
        (site / "sub").rename(site.parent / "moved")
        os.symlink(elsewhere, site / "sub")
        swapped = await fetch(port, "GET", "/static/sub/x.js")
    assert swapped.status == 404
    assert swapped.json()["error"] == "not_found"


async def test_compression_keeps_the_weak_etag_and_drops_the_length(
    tmp_path: Path,
) -> None:
    (tmp_path / "big.css").write_text("body { color: red }\n" * 400)
    compression = CompressionSettings(enabled=True)
    settings = AppSettings(compression=compression)
    app = Hinoki(settings=settings, include=[http.Static("/static", tmp_path)])
    async with serving(app, compression=compression.native_options()) as port:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"GET /static/big.css HTTP/1.1\r\nhost: t\r\n"
            b"accept-encoding: gzip\r\nconnection: close\r\n\r\n"
        )
        raw = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    headers = dict(
        line.split(": ", 1) for line in head.decode("latin-1").split("\r\n")[1:]
    )
    assert headers["content-encoding"] == "gzip"
    assert headers["etag"].startswith('W/"')
    assert "content-length" not in headers
    assert headers["transfer-encoding"] == "chunked"
    assert gzip.decompress(dechunk(body)) == (tmp_path / "big.css").read_bytes()


def dechunk(body: bytes) -> bytes:
    out = b""
    while body:
        size, _, rest = body.partition(b"\r\n")
        length = int(size, 16)
        if length == 0:
            break
        out += rest[:length]
        body = rest[length + 2 :]
    return out


@pytest.fixture
def two_places() -> Iterator[None]:
    previous = core._static_places(2)
    try:
        yield
    finally:
        core._static_places(previous)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.usefixtures("two_places")
async def test_native_opens_beyond_the_places_answer_503(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    async with serving(app) as port:
        for name in ("img.svg", "sub/x.js"):
            (site / name).unlink()
            os.mkfifo(site / name)
        held = [
            asyncio.create_task(fetch(port, "GET", "/static/img.svg")),
            asyncio.create_task(fetch(port, "GET", "/static/sub/x.js")),
        ]
        await asyncio.sleep(0.2)
        try:
            crowd = await asyncio.wait_for(
                asyncio.gather(
                    *(fetch(port, "GET", "/static/app.css") for _ in range(200))
                ),
                10,
            )
        finally:
            for name in ("img.svg", "sub/x.js"):
                os.close(os.open(site / name, os.O_WRONLY | os.O_NONBLOCK))
        released = await asyncio.wait_for(asyncio.gather(*held), 10)
        after = await fetch(port, "GET", "/static/app.css")
    assert {answer.status for answer in crowd} == {503}
    assert all(answer.json()["error"] == "overloaded" for answer in crowd)
    assert all(dict(answer.headers).get("retry-after") for answer in crowd)
    assert [answer.status for answer in released] == [404, 404]
    assert after.status == 200
