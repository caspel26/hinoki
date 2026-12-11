"""``http.Static`` on the Python lane: the hostile request table, conditional
requests, prefix ownership, access, mounting and what stays out of the docs.

Requests carry ``raw_path`` the way a real server sets it: routing reads the
raw path and percent-decodes the tail after the match."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from hinoki import Access, Hinoki, core, http
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.cli.doctor import _lane_check
from hinoki.errors import RegistrationError
from hinoki.routing import Mount
from hinoki.runtime.laneplan import decide_lanes, explain
from hinoki.runtime.pipeline import Pipeline
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter, WSGIStartupError
from tests.providers import TokenAuth

CSS = b"body{color:#123}"
JS = b"console.log(1)"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
SVG_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"

# (method, raw target, expected status); every 404 is the normal not-found answer.
HOSTILE: list[tuple[str, str, int]] = [
    ("GET", "/static/../app.py", 404),
    ("GET", "/static/%2e%2e/%2e%2e/etc/passwd", 404),
    ("GET", "/static/sub%2f..%2f..%2fsecret", 404),
    ("GET", "/static/sub%2Fx.js", 200),
    ("GET", "/static/..%5c..%5capp.py", 404),
    ("GET", "/static/app.css%00.png", 404),
    ("GET", "/static//etc/passwd", 404),
    ("GET", "/static/%2Fetc%2Fpasswd", 404),
    ("GET", "/static/%252e%252e/app.css", 404),
    ("GET", "/static/.env", 404),
    ("GET", "/static/.git/config", 404),
    ("GET", "/static/.ENV", 404),
    ("GET", "/static/.Env", 404),
    ("GET", "/static/alias.css", 404),
    ("GET", "/static/leak", 404),
    ("GET", "/static/up/app.css", 404),
    ("GET", "/static/APP.CSS", 404),
    ("GET", "/static/app.css::$DATA", 404),
    ("GET", "/static/CON", 404),
    ("GET", "/static/aux.css", 404),
    ("GET", "/static/app.css.", 404),
    ("GET", "/static/%ff", 400),
    ("GET", "/static", 404),
    ("GET", "/static/", 404),
    ("GET", "/static/sub", 404),
    ("GET", "/static/sub/", 404),
    ("GET", "/static/" + "a/" * 2048 + "x", 404),
    ("POST", "/static/app.css", 405),
]


def build_tree(base: Path) -> Path:
    """The served directory of the design's hostile table, next to a secret."""
    root = base / "site"
    (root / "sub").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "app.css").write_bytes(CSS)
    (root / "sub" / "x.js").write_bytes(JS)
    (root / ".env").write_text("SECRET=1")
    (root / ".git" / "config").write_text("[core]")
    (root / "img.svg").write_bytes(SVG)
    (base / "app.py").write_text("secret = 1")
    (base / "secret").write_text("secret")
    if sys.platform != "win32":
        # Names no platform may serve; this file system allows them.
        for name in ("CON", "aux.css", "app.css.", "app.css::$DATA"):
            (root / name).write_text("never")
        os.symlink(base / "secret", root / "leak")
        os.symlink("..", root / "up")
        os.symlink(".env", root / "alias.css")
    return root


@pytest.fixture
def site(tmp_path: Path) -> Path:
    return build_tree(tmp_path)


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


async def call(
    app: Hinoki,
    method: str,
    target: str,
    headers: dict[str, str] | None = None,
) -> Answer:
    """One request with ``raw_path`` set as a server sets it."""
    raw, _, query = target.partition("?")
    scope = {
        "type": "http",
        "method": method,
        "path": unquote(raw),
        "raw_path": raw.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": [
            (name.encode(), value.encode())
            for name, value in {"host": "testserver", **(headers or {})}.items()
        ],
    }
    sent: list[dict[str, Any]] = []
    asked = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if asked.is_set():  # the client stays connected until the answer ends
            await asyncio.Event().wait()
        asked.set()
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app.asgi()(scope, receive, send)
    start = sent[0]
    body = b"".join(m.get("body", b"") for m in sent[1:])
    found = {k.decode(): v.decode() for k, v in start["headers"]}
    return Answer(start["status"], found, body)


@asynccontextmanager
async def started(app: Hinoki) -> AsyncIterator[Hinoki]:
    async with ASGIClient(app, strict_errors=False):
        yield app


def static_app(root: Path, *items: Any, **options: Any) -> tuple[Hinoki, http.Static]:
    static = http.Static("/static", root, **options)
    return Hinoki(include=[static, *items]), static


@pytest.mark.parametrize(("method", "target", "status"), HOSTILE)
async def test_hostile_requests_reach_no_file_outside_the_manifest(
    site: Path, method: str, target: str, status: int
) -> None:
    app, _ = static_app(site)
    async with started(app):
        answer = await call(app, method, target)
    assert answer.status == status, answer
    if status == 200:
        assert answer.body == JS
    elif status == 404:
        assert answer.headers["content-type"] == "application/json"
        assert b'"error":"not_found"' in answer.body
    elif status == 400:
        assert b'"error":"bad_path_encoding"' in answer.body
    else:
        assert answer.headers["allow"] == "GET, HEAD"


async def test_a_file_is_served_with_its_validators(site: Path) -> None:
    app, static = static_app(site)
    async with started(app):
        answer = await call(app, "GET", "/static/app.css", {"range": "bytes=0-1"})
    token = static.manifest.token("app.css")
    assert answer.status == 200
    assert answer.body == CSS  # a Range header still gets the whole file
    assert answer.headers["content-type"] == "text/css; charset=utf-8"
    assert answer.headers["content-length"] == str(len(CSS))
    assert answer.headers["accept-ranges"] == "none"
    assert answer.headers["etag"] == f'W/"{token}"'
    assert answer.headers["cache-control"] == "no-cache"
    assert answer.headers["last-modified"].endswith(" GMT")
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in answer.headers


async def test_head_sends_the_headers_without_the_body(site: Path) -> None:
    app = Hinoki(implicit_head=False, include=[http.Static("/static", site)])
    async with started(app):
        answer = await call(app, "HEAD", "/static/app.css")
    assert answer.status == 200
    assert answer.body == b""
    assert answer.headers["content-length"] == str(len(CSS))


@pytest.mark.parametrize("form", ["weak", "strong", "star", "list"])
async def test_a_matching_validator_answers_304(site: Path, form: str) -> None:
    app, static = static_app(site)
    token = None
    async with started(app):
        token = static.manifest.token("app.css")
        value = {
            "weak": f'W/"{token}"',
            "strong": f'"{token}"',
            "star": "*",
            "list": f'W/"x", W/"{token}"',
        }[form]
        answer = await call(app, "GET", "/static/app.css", {"if-none-match": value})
    assert answer.status == 304
    assert answer.body == b""
    assert answer.headers["etag"] == f'W/"{token}"'
    assert answer.headers["cache-control"] == "no-cache"
    assert "last-modified" in answer.headers
    assert "content-length" not in answer.headers


async def test_if_modified_since_answers_304_unless_it_cannot_be_read(
    site: Path,
) -> None:
    app, _ = static_app(site)
    async with started(app):
        first = await call(app, "GET", "/static/app.css")
        since = first.headers["last-modified"]
        same = await call(app, "GET", "/static/app.css", {"if-modified-since": since})
        garbage = await call(
            app, "GET", "/static/app.css", {"if-modified-since": "garbage"}
        )
        both = await call(
            app,
            "GET",
            "/static/app.css",
            {"if-modified-since": since, "if-none-match": 'W/"other"'},
        )
    assert same.status == 304
    assert garbage.status == 200
    assert both.status == 200  # If-None-Match decides when present


async def test_the_version_token_makes_the_answer_immutable(site: Path) -> None:
    app, static = static_app(site)
    async with started(app):
        url = static.url("app.css")
        current = await call(app, "GET", url)
        old = await call(app, "GET", "/static/app.css?v=old")
    assert url == f"/static/app.css?v={static.manifest.token('app.css')}"
    assert current.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert old.headers["cache-control"] == "no-cache"


async def test_an_svg_is_sandboxed(site: Path) -> None:
    app, _ = static_app(site)
    async with started(app):
        answer = await call(app, "GET", "/static/img.svg")
    assert answer.headers["content-type"] == "image/svg+xml"
    assert answer.headers["content-security-policy"] == SVG_POLICY
    assert answer.body == SVG


async def test_xml_is_sandboxed_and_html_is_not(site: Path) -> None:
    (site / "feed.xml").write_bytes(b"<feed/>")
    (site / "page.html").write_bytes(b"<p>page</p>")
    app, _ = static_app(site)
    async with started(app):
        xml = await call(app, "GET", "/static/feed.xml")
        html = await call(app, "GET", "/static/page.html")
    assert xml.headers["content-type"] == "application/xml"
    assert xml.headers["content-security-policy"] == SVG_POLICY
    assert html.headers["content-type"] == "text/html; charset=utf-8"
    assert "content-security-policy" not in html.headers


async def test_files_changed_after_startup_are_served_as_they_are(
    site: Path,
) -> None:
    app, _ = static_app(site)
    async with started(app):
        (site / "app.css").write_bytes(CSS * 3)
        grown = await call(app, "GET", "/static/app.css")
        (site / "sub" / "x.js").unlink()
        removed = await call(app, "GET", "/static/sub/x.js")
        (site / "new.css").write_bytes(CSS)
        added = await call(app, "GET", "/static/new.css")
    assert grown.status == 200
    assert grown.headers["content-length"] == str(len(CSS) * 3)
    assert grown.body == CSS * 3
    assert removed.status == 404
    assert added.status == 404  # new files need a restart


async def test_the_host_policy_applies(site: Path) -> None:
    settings = AppSettings(allowed_hosts=("testserver",))
    app = Hinoki(settings=settings, include=[http.Static("/static", site)])
    async with started(app):
        refused = await call(app, "GET", "/static/app.css", {"host": "evil.example"})
        served = await call(app, "GET", "/static/app.css")
    assert refused.status == 400
    assert b'"error":"disallowed_host"' in refused.body
    assert served.status == 200


async def test_an_access_policy_protects_the_mount(site: Path) -> None:
    access = Access(auth=TokenAuth(), permissions=["posts:write"])
    app, _ = static_app(site, access=access)
    async with started(app):
        anonymous = await call(app, "GET", "/static/app.css")
        reader = await call(
            app, "GET", "/static/app.css", {"authorization": "Bearer reader-token"}
        )
        editor = await call(
            app, "GET", "/static/app.css", {"authorization": "Bearer editor-token"}
        )
    assert anonymous.status == 401
    assert reader.status == 403
    assert editor.status == 200
    assert editor.body == CSS


async def test_a_protected_mount_is_cached_privately(site: Path) -> None:
    access = Access(auth=TokenAuth(), permissions=["posts:write"])
    app, static = static_app(site, access=access)
    editor = {"authorization": "Bearer editor-token"}
    async with started(app):
        url = static.url("app.css")
        versioned = await call(app, "GET", url, editor)
        plain = await call(app, "GET", "/static/app.css", editor)
        etag = {**editor, "if-none-match": plain.headers["etag"]}
        kept = await call(app, "GET", url, etag)
        revalidated = await call(app, "GET", "/static/app.css", etag)
    immutable = "private, max-age=31536000, immutable"
    assert (versioned.status, versioned.headers["cache-control"]) == (200, immutable)
    assert (plain.status, plain.headers["cache-control"]) == (200, "private, no-cache")
    assert (kept.status, kept.headers["cache-control"]) == (304, immutable)
    assert revalidated.status == 304
    assert revalidated.headers["cache-control"] == "private, no-cache"


async def test_a_mount_places_the_prefix_and_the_urls(site: Path) -> None:
    static = http.Static("/static", site)
    app = Hinoki(include=[Mount("/assets", static)])
    with pytest.raises(RuntimeError, match="has not started"):
        static.url("app.css")
    async with started(app):
        url = static.url("sub/x.js")
        answer = await call(app, "GET", url)
        bare = await call(app, "GET", "/static/sub/x.js")
        with pytest.raises(LookupError, match=r"\.env"):
            static.url(".env")
    assert url.startswith("/assets/static/sub/x.js?v=")
    assert answer.status == 200
    assert answer.body == JS
    assert bare.status == 404


def test_the_url_of_a_name_is_percent_encoded(tmp_path: Path) -> None:
    (tmp_path / "a b#c.css").write_text("x")
    static = http.Static("/static", tmp_path)
    Hinoki(include=[static]).prepare()
    assert static.url("a b#c.css").startswith("/static/a%20b%23c.css?v=")


async def test_two_mounts_live_side_by_side(site: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "app.css").write_text("other")
    app = Hinoki(
        include=[
            Mount("/a", http.Static("/static", site)),
            Mount("/b", http.Static("/static", other)),
            http.Static("/media", other),
        ]
    )
    async with started(app):
        first = await call(app, "GET", "/a/static/app.css")
        second = await call(app, "GET", "/b/static/app.css")
        third = await call(app, "GET", "/media/app.css")
    assert (first.body, second.body, third.body) == (CSS, b"other", b"other")


@http.get("/static/extra")
async def extra() -> dict[str, str]:
    return {}


@http.get("/static")
async def bare() -> dict[str, str]:
    return {}


@http.get("/statics/list")
async def beside() -> dict[str, str]:
    return {}


@pytest.mark.parametrize("route", [extra, bare])
@pytest.mark.parametrize("static_first", [True, False])
def test_the_prefix_belongs_to_the_mount(
    site: Path, route: Any, static_first: bool
) -> None:
    static = http.Static("/static", site)
    app = Hinoki()
    first, second = (static, route) if static_first else (route, static)
    app.include(first)
    with pytest.raises(RegistrationError, match="belongs to the mount"):
        app.include(second)
    assert len(app.routes) == 1  # the failed include changed nothing


def test_a_nested_mount_and_a_neighbour(site: Path) -> None:
    with pytest.raises(RegistrationError, match="belongs to the mount"):
        Hinoki(include=[http.Static("/static", site), http.Static("/static/img", site)])
    app = Hinoki(include=[http.Static("/static", site), beside])
    assert len(app.routes) == 2


@pytest.mark.parametrize("prefix", ["/", "", "static", "/static/", "/a//b", "/{x}"])
def test_a_bad_prefix_is_refused(site: Path, prefix: str) -> None:
    with pytest.raises(ValueError, match="Static prefix"):
        http.Static(prefix, site)


def test_a_static_under_a_path_parameter_is_refused(site: Path) -> None:
    with pytest.raises(RegistrationError, match="path parameter"):
        Hinoki(include=[Mount("/{tenant}", http.Static("/static", site))])


def test_one_static_cannot_be_mounted_twice(site: Path) -> None:
    static = http.Static("/static", site)
    Hinoki(include=[Mount("/a", static)])
    with pytest.raises(RegistrationError, match="already included"):
        Hinoki(include=[Mount("/b", static)])


def test_nothing_is_read_before_startup(tmp_path: Path) -> None:
    static = http.Static("/static", tmp_path / "missing")
    app = Hinoki(include=[static])  # declaring it touches no file
    with pytest.raises(RegistrationError, match="does not exist") as caught:
        app.asgi()
    assert "/static" in str(caught.value)


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda base: base / "site" / "app.css", "not a directory"),
        (lambda _: Path("/"), "file system root"),
    ],
)
def test_a_directory_that_cannot_be_served_stops_startup(
    site: Path, make: Any, message: str
) -> None:
    app = Hinoki(include=[http.Static("/static", make(site.parent))])
    with pytest.raises(RegistrationError, match=message):
        app.prepare()


async def test_a_bad_directory_fails_the_lifespan(tmp_path: Path) -> None:
    app = Hinoki(include=[http.Static("/static", tmp_path / "missing")])
    messages: list[dict[str, Any]] = []
    received = iter([{"type": "lifespan.startup"}])

    async def receive() -> dict[str, Any]:
        return next(received)

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app({"type": "lifespan"}, receive, send)
    assert messages[0]["type"] == "lifespan.startup.failed"
    assert "/static" in messages[0]["message"]


def test_an_empty_directory_starts_and_serves_nothing(tmp_path: Path) -> None:
    static = http.Static("/static", tmp_path)
    Hinoki(include=[static]).prepare()
    assert len(static.manifest) == 0


async def test_the_mount_stays_out_of_the_documents(site: Path) -> None:
    @http.get("/info")
    async def info() -> dict[str, str]:
        return {}

    app = Hinoki(include=[http.Static("/static", site), info], llms_url="/llms.txt")
    assert list(app.openapi()["paths"]) == ["/info"]
    async with ASGIClient(app) as client:
        llms = (await client.get("/llms.txt")).body
    assert "/info" in llms
    assert "static" not in llms.lower()


def test_mcp_selection_skips_the_mount(site: Path) -> None:
    @http.get("/info")
    async def info() -> dict[str, str]:
        return {}

    app = Hinoki(include=[http.Static("/static", site), info])
    app.include(*expose_as_mcp(app, tools=["*"], access=None, public=True))


def test_wsgi_refuses_the_mount_by_name(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    with pytest.raises(WSGIStartupError, match=r"http\.Static at /static"):
        WSGIAdapter(app).start()


def test_the_lane_report_names_the_static_mode(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    (decision,) = decide_lanes(Pipeline(app))
    assert (decision.lane, decision.mode) == ("native", "static")
    assert decision.blockers == ()


def test_a_protected_mount_is_reported_on_the_python_lane(site: Path) -> None:
    access = Access(auth=TokenAuth())
    app = Hinoki(include=[http.Static("/static", site, access=access)])
    (decision,) = decide_lanes(Pipeline(app))
    assert (decision.lane, decision.mode) == ("python", "static")
    assert decision.reason == "static_access"
    assert explain(decision.blockers[0])[1] is None


def test_preparing_twice_walks_the_directory_once(site: Path) -> None:
    static = http.Static("/static", site)
    app = Hinoki(include=[static])
    app.prepare()
    first = static.manifest
    (site / "late.css").write_text("x")
    app.prepare()
    assert static.manifest is first
    assert "late.css" not in first


def test_the_route_is_public_on_purpose(site: Path) -> None:
    (route,) = Hinoki(include=[http.Static("/static", site)]).routes
    assert route.access is None
    assert route.public_reason
    assert route.head is True
    assert route.path == "/static/{*path}"


@pytest.fixture
def two_places() -> Iterator[None]:
    previous = core._static_places(2)
    try:
        yield
    finally:
        core._static_places(previous)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.usefixtures("two_places")
async def test_opens_beyond_the_places_answer_503_and_none_hang(site: Path) -> None:
    app, _ = static_app(site)
    async with started(app):
        for name in ("img.svg", "sub/x.js"):
            # A pipe swapped in after startup holds its open until a writer comes.
            (site / name).unlink()
            os.mkfifo(site / name)
        held = [
            asyncio.create_task(call(app, "GET", "/static/img.svg")),
            asyncio.create_task(call(app, "GET", "/static/sub/x.js")),
        ]
        await asyncio.sleep(0.2)
        try:
            crowd = await asyncio.wait_for(
                asyncio.gather(
                    *(call(app, "GET", "/static/app.css") for _ in range(200))
                ),
                10,
            )
        finally:
            for name in ("img.svg", "sub/x.js"):
                fd = os.open(site / name, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
        released = await asyncio.wait_for(asyncio.gather(*held), 10)
        after = await call(app, "GET", "/static/app.css")
    assert {answer.status for answer in crowd} == {503}
    assert all(b'"error":"overloaded"' in answer.body for answer in crowd)
    assert all("retry-after" in answer.headers for answer in crowd)
    assert [answer.status for answer in released] == [404, 404]
    assert after.status == 200


def test_the_doctor_counts_a_public_mount_as_native(site: Path) -> None:
    app = Hinoki(include=[http.Static("/static", site)])
    check = _lane_check(app)
    assert "1 native (0 CRUD, 0 driven, 0 start in a task, 1 static)" in check.message
