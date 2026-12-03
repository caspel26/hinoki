"""``check_host=False``: one literal GET path answers any ``Host``, and nothing
else about the host policy changes on Kiso, ASGI or WSGI."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes

import pytest

from hinoki import (
    API,
    Access,
    Caller,
    Hinoki,
    RouteGroup,
    Schema,
    core,
    crud,
    http,
)
from hinoki.__main__ import main
from hinoki.admin import Admin
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.http import Middleware, MiddlewareRequest, Next, Request, Response
from hinoki.orm import Model, pk
from hinoki.routing import Mount
from hinoki.runtime.kiso import KisoWorker
from hinoki.sessions import Session, SessionAuth
from hinoki.settings import AppSettings, CorsSettings, SecuritySettings, ServerSettings
from hinoki.terminal import Style
from hinoki.websocket import WebSocket, websocket
from hinoki.wsgi import WSGIAdapter
from tests.harness import Client

ALLOWED = "app.example.com"
EVIL = "evil.example"
ORIGIN = "https://ui.example"
SECRET = "s" * 40
_WORK = tempfile.TemporaryDirectory(prefix="hinoki-hostexempt-")
DATABASE = f"sqlite://{Path(_WORK.name) / 'app.sqlite3'}"
SERVERS = ["asgi", "wsgi", "kiso"]
KEY = b"k" * 32


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", KEY),)


class Marked(Middleware):
    async def __call__(self, request: MiddlewareRequest, call_next: Next) -> Response:
        return (await call_next()).with_header("x-marked", "1")


@http.get("/health", check_host=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


# Middleware and ``Request`` keep this one on the Python lane of Kiso.
@http.get("/ready", check_host=False, middleware=(Marked(),))
async def ready(request: Request) -> dict[str, str]:
    return {"host": request.host}


@http.post("/ready")
async def write_ready() -> dict[str, str]:
    return {}


# Claims-only authentication: Kiso answers the 401 itself.
@http.get("/token", access=Access(Tokens()), check_host=False)
async def token() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/other")
async def other() -> dict[str, str]:
    return {"status": "ok"}


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes

    @property
    def error(self) -> str:
        return str(json.loads(self.body)["error"])


Send = Callable[..., Awaitable[Answer]]
Headers = list[tuple[str, str]]


def exempt_app(**settings: Any) -> Hinoki:
    settings.setdefault("allowed_hosts", (ALLOWED,))
    settings.setdefault("cors", CorsSettings(origins=(ORIGIN,)))
    return Hinoki(
        settings=AppSettings(**settings),
        include=[health, ready, write_ready, token, other],
    )


@asynccontextmanager
async def asgi_server(app: Hinoki) -> AsyncIterator[Send]:
    client = Client(app.asgi())
    assert await client.lifespan_event("startup") == "lifespan.startup.complete"

    async def send(
        method: str,
        target: str,
        host: str | None = EVIL,
        headers: Headers | None = None,
        version: str = "1.1",
    ) -> Answer:
        path, _, query = target.partition("?")
        sent = [] if host is None else [("host", host)]
        scope: dict[str, Any] = {
            "type": "http",
            "http_version": version,
            "method": method,
            "scheme": "http",
            "path": unquote_to_bytes(path).decode(),
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "headers": [(k.encode(), v.encode()) for k, v in sent + (headers or [])],
            "client": ("127.0.0.1", 5000),
        }
        messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def collect(message: Any) -> None:
            messages.append(message)

        await client.adapter(scope, receive, collect)
        start = messages[0]
        found = {k.decode(): v.decode("latin-1") for k, v in start["headers"]}
        body = b"".join(m.get("body", b"") for m in messages[1:])
        return Answer(start["status"], found, b"" if method == "HEAD" else body)

    try:
        yield send
    finally:
        await client.lifespan_event("shutdown")


@asynccontextmanager
async def wsgi_server(app: Hinoki) -> AsyncIterator[Send]:
    adapter = WSGIAdapter(app)

    async def send(
        method: str,
        target: str,
        host: str | None = EVIL,
        headers: Headers | None = None,
        version: str = "1.1",
    ) -> Answer:
        path, _, query = target.partition("?")
        environ: dict[str, Any] = {
            "REQUEST_METHOD": method,
            "PATH_INFO": unquote_to_bytes(path).decode("latin-1"),
            "QUERY_STRING": query,
            "SERVER_NAME": "t",
            "SERVER_PORT": "80",
            "SERVER_PROTOCOL": f"HTTP/{version}",
            "REMOTE_ADDR": "127.0.0.1",
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(b""),
        }
        if host is not None:
            environ["HTTP_HOST"] = host
        for name, value in headers or []:
            environ["HTTP_" + name.upper().replace("-", "_")] = value
        seen: list[tuple[str, list[tuple[str, str]]]] = []

        def call() -> bytes:
            return b"".join(adapter(environ, lambda s, h: seen.append((s, h))))

        body = await asyncio.to_thread(call)
        status, found = seen[0]
        return Answer(
            int(status.split()[0]),
            {k.lower(): v for k, v in found},
            b"" if method == "HEAD" else body,
        )

    try:
        yield send
    finally:
        await asyncio.to_thread(adapter.close)


async def exchange(port: int, request: str) -> Answer:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(request.encode())
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
    status_line, *lines = head.decode("latin-1").strip().split("\r\n")
    headers = {k.lower(): v.strip() for k, v in (x.split(":", 1) for x in lines)}
    status = int(status_line.split()[1])
    body = b""
    if status != 101 and not request.startswith("HEAD "):
        length = int(headers.get("content-length", "0"))
        body = await asyncio.wait_for(reader.readexactly(length), 5)
    writer.close()
    return Answer(status, headers, body)


@asynccontextmanager
async def kiso_server(app: Hinoki) -> AsyncIterator[Send]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()

    async def send(
        method: str,
        target: str,
        host: str | None = EVIL,
        headers: Headers | None = None,
        version: str = "1.1",
    ) -> Answer:
        sent = [] if host is None else [("host", host)]
        lines = "".join(f"{k}: {v}\r\n" for k, v in sent + (headers or []))
        return await exchange(
            port,
            f"{method} {target} HTTP/{version}\r\n{lines}content-length: 0\r\n\r\n",
        )

    try:
        yield send
    finally:
        await worker.stop()


STARTERS = {"asgi": asgi_server, "wsgi": wsgi_server, "kiso": kiso_server}


@pytest.fixture(params=SERVERS)
async def server(request: pytest.FixtureRequest) -> AsyncIterator[tuple[str, Send]]:
    async with STARTERS[request.param](exempt_app()) as send:
        yield request.param, send


@pytest.mark.parametrize("host", ["10.1.2.3:8080", EVIL, "", "[bad", ALLOWED])
@pytest.mark.parametrize("path", ["/health", "/ready", "/health?x=1"])
async def test_an_exempt_get_and_head_answer_any_host(
    server: tuple[str, Send], path: str, host: str
) -> None:
    _, send = server
    assert (await send("GET", path, host)).status == 200
    head = await send("HEAD", path, host)
    assert (head.status, head.body) == (200, b"")


async def test_the_request_host_of_an_exempt_action_is_the_unchecked_header(
    server: tuple[str, Send],
) -> None:
    _, send = server
    reply = await send("GET", "/ready")
    assert json.loads(reply.body) == {"host": EVIL}
    assert reply.headers["x-marked"] == "1"


async def test_other_actions_still_refuse_the_host(server: tuple[str, Send]) -> None:
    _, send = server
    for path in ("/other", "/nope", "/other?/health"):
        reply = await send("GET", path)
        assert (reply.status, reply.error) == (400, "disallowed_host"), path


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
@pytest.mark.parametrize("path", ["/health", "/ready"])
async def test_other_methods_on_an_exempt_path_refuse_the_host(
    server: tuple[str, Send], method: str, path: str
) -> None:
    _, send = server
    preflight = [("origin", ORIGIN), ("access-control-request-method", "GET")]
    for headers in ([], preflight):
        reply = await send(method, path, headers=headers)
        assert (reply.status, reply.error) == (400, "disallowed_host")


async def test_an_allowed_host_keeps_the_405_and_the_preflight(
    server: tuple[str, Send],
) -> None:
    _, send = server
    refused = await send("POST", "/health", ALLOWED)
    assert (refused.status, refused.headers["allow"]) == (405, "GET, HEAD")
    preflight = await send(
        "OPTIONS",
        "/health",
        ALLOWED,
        [("origin", ORIGIN), ("access-control-request-method", "GET")],
    )
    assert preflight.status == 204
    assert preflight.headers["access-control-allow-origin"] == ORIGIN


@pytest.mark.parametrize(
    "path", ["/health/", "/health;x", "//health", "/HEALTH", "/health%2F", "/ready/x"]
)
async def test_only_the_exact_path_is_exempt(
    server: tuple[str, Send], path: str
) -> None:
    _, send = server
    reply = await send("GET", path)
    assert (reply.status, reply.error) == (400, "disallowed_host")


async def test_the_path_is_read_the_way_the_server_routes_it(
    server: tuple[str, Send],
) -> None:
    kind, send = server
    reply = await send("GET", "/heal%74h")
    # WSGI hands the application a decoded PATH_INFO, which it routes as /health.
    assert reply.status == (200 if kind == "wsgi" else 400)


async def test_repeated_hosts_are_never_exempt(server: tuple[str, Send]) -> None:
    kind, send = server
    joined = {
        "asgi": (EVIL, [("host", ALLOWED)]),
        "wsgi": (f"{EVIL},{ALLOWED}", []),
        "kiso": (EVIL, [("host", ALLOWED)]),
    }
    host, headers = joined[kind]
    reply = await send("GET", "/health", host, headers)
    assert reply.status == 400
    assert reply.error == ("bad_host" if kind == "kiso" else "disallowed_host")
    # HTTP/1.0 has no one-Host rule, but a repeated header is still refused.
    assert (await send("GET", "/health", host, headers, "1.0")).status == 400


async def test_only_http_1_0_may_leave_the_host_out(
    server: tuple[str, Send],
) -> None:
    kind, send = server
    reply = await send("GET", "/health", None)
    assert reply.status == 400
    assert reply.error == ("bad_host" if kind == "kiso" else "disallowed_host")
    assert (await send("GET", "/health", None, version="1.0")).status == 200
    assert (await send("GET", "/other", None, version="1.0")).status == 400


async def test_an_exempt_answer_keeps_the_policy_headers(
    server: tuple[str, Send],
) -> None:
    _, send = server
    asked = [("origin", ORIGIN)]
    exempt = await send("GET", "/health", EVIL, asked)
    ordinary = await send("GET", "/other", ALLOWED, asked)
    for name in (
        "x-content-type-options",
        "x-frame-options",
        "referrer-policy",
        "access-control-allow-origin",
    ):
        assert exempt.headers[name] == ordinary.headers[name]
    assert exempt.headers["x-request-id"]


async def test_an_exempt_action_still_authenticates(
    server: tuple[str, Send],
) -> None:
    _, send = server
    assert (await send("GET", "/token")).status == 401
    signed = core.jwt_encode(
        core.encode_json({"sub": "probe", "exp": 4_102_444_800}),
        (None, "HS256", KEY, False),
    )
    bearer = [("authorization", f"Bearer {signed}")]
    assert (await send("GET", "/token", headers=bearer)).status == 200


@pytest.mark.parametrize("kind", SERVERS)
async def test_no_https_redirect_is_built_from_a_disallowed_host(kind: str) -> None:
    app = exempt_app(security=SecuritySettings(redirect_https=True))
    async with STARTERS[kind](app) as send:
        for path in ("/health", "/ready"):
            reply = await send("GET", path)
            assert reply.status == 200
            assert "location" not in reply.headers
            allowed = await send("GET", path, ALLOWED)
            assert allowed.status == 308
            assert allowed.headers["location"] == f"https://{ALLOWED}{path}"
        assert (await send("GET", "/other")).status == 400


@pytest.mark.parametrize("kind", ["asgi", "kiso"])
async def test_a_forwarded_host_from_a_trusted_proxy_is_judged_the_same(
    kind: str,
) -> None:
    server = ServerSettings(
        trusted_proxies=("127.0.0.1/32",), trust_forwarded_host=True
    )
    async with STARTERS[kind](exempt_app(server=server)) as send:
        forwarded = [("x-forwarded-host", EVIL)]
        assert (await send("GET", "/health", ALLOWED, forwarded)).status == 200
        assert (await send("GET", "/other", ALLOWED, forwarded)).status == 400


def upgrade(path: str, host: str, *extra: str) -> str:
    lines = [f"GET {path} HTTP/1.1", f"host: {host}", "connection: upgrade"]
    lines += ["upgrade: websocket", *extra]
    return "\r\n".join(lines) + "\r\n\r\n"


async def test_kiso_never_exempts_an_upgrade_request() -> None:
    worker = KisoWorker(exempt_app(), "127.0.0.1", 0)
    port = await worker.start()
    key = "sec-websocket-key: dGhlIHNhbXBsZSBub25jZQ=="
    offers = [
        ("sec-websocket-version: 13", key),
        ("sec-websocket-version: 13",),
        ("sec-websocket-version: 8", key),
    ]
    try:
        for path in ("/health", "/ready"):
            for offer in offers:
                reply = await exchange(port, upgrade(path, EVIL, *offer))
                assert (reply.status, reply.error) == (400, "disallowed_host")
    finally:
        await worker.stop()


@websocket("/live")
async def live(socket: WebSocket) -> None:
    await socket.send_text("hi")


@pytest.mark.parametrize("kind", ["asgi", "kiso"])
async def test_the_loopback_rule_still_guards_the_admin_and_websockets(
    kind: str,
) -> None:
    app = Hinoki(
        settings=AppSettings(debug=True),
        include=[health, live, Admin(secret=SECRET)],
        modules=[DatabaseModule(DATABASE, max_size=1)],
    )
    assert all(r.check_host for r in app.routes if r.path.startswith("/admin"))
    async with STARTERS[kind](app) as send:
        assert (await send("GET", "/health")).status == 200
        for method, path in (("GET", "/admin"), ("GET", "/admin/login")):
            reply = await send(method, path)
            assert (reply.status, reply.error) == (400, "disallowed_host")
        posted = await send("POST", "/admin/login", headers=[("origin", EVIL)])
        assert (posted.status, posted.error) == (400, "disallowed_host")


async def handshake(client: Client, path: str) -> list[str]:
    """The message types an ASGI WebSocket handshake under ``EVIL`` gets."""
    sent: list[str] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def collect(message: Any) -> None:
        sent.append(message["type"])

    scope: Any = {
        "type": "websocket",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", EVIL.encode())],
        "client": ("127.0.0.1", 5000),
        "subprotocols": [],
    }
    await client.adapter(scope, receive, collect)
    return sent


async def test_a_websocket_handshake_to_a_foreign_host_stays_refused() -> None:
    app = Hinoki(settings=AppSettings(allowed_hosts=(ALLOWED,)), include=[health, live])
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    key = "sec-websocket-key: dGhlIHNhbXBsZSBub25jZQ=="
    try:
        for path in ("/live", "/health"):
            offer = upgrade(path, EVIL, "sec-websocket-version: 13", key)
            assert (await exchange(port, offer)).status == 400
    finally:
        await worker.stop()
    client = Client(app.asgi())
    assert await client.lifespan_event("startup") == "lifespan.startup.complete"
    for path in ("/live", "/health"):
        assert "websocket.accept" not in await handshake(client, path)
    await client.lifespan_event("shutdown")


@pytest.mark.parametrize("kind", SERVERS)
async def test_the_startup_probe_stays_host_checked(kind: str) -> None:
    app = Hinoki(settings=AppSettings(allowed_hosts=(ALLOWED,)), startup_url="/start")
    async with STARTERS[kind](app) as send:
        assert (await send("GET", "/start", "10.1.2.3:8000")).status == 400
        # What a probe with a configured Host header sends.
        assert (await send("GET", "/start", ALLOWED)).status == 200


@pytest.mark.parametrize("kind", SERVERS)
async def test_prefixes_from_mounts_groups_and_classes_are_exempted(
    kind: str,
) -> None:
    group = RouteGroup("/internal")

    @group.get("/ready", check_host=False)
    async def grouped() -> dict[str, str]:
        return {}

    class Probes(API, path="/probes"):
        @http.get("", check_host=False)
        async def live(self) -> dict[str, str]:
            return {}

    app = Hinoki(
        settings=AppSettings(allowed_hosts=(ALLOWED,)),
        include=[Mount("/x", health), group, Probes],
    )
    async with STARTERS[kind](app) as send:
        for path in ("/x/health", "/internal/ready", "/probes"):
            assert (await send("GET", path)).status == 200, path
        for path in ("/health", "/ready", "/x"):
            assert (await send("GET", path)).status == 400, path


def test_only_get_declarations_take_the_option() -> None:
    group = RouteGroup()
    for declare in (group.post, group.put, group.patch, group.delete, group.query):
        with pytest.raises(ValueError, match="only for GET"):
            declare("/x", check_host=False)
    with pytest.raises(ValueError, match="takes True or False"):
        group.get("/x", check_host="no")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="takes True or False"):
        http.get("/x", check_host=0)(lambda: None)  # type: ignore[arg-type]
    for undeclared in (http.post, http.put, http.patch, http.delete, http.query):
        with pytest.raises(TypeError):
            undeclared("/x", check_host=False)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/items/{id}", "needs a literal path"),
        ("/doc%73", "without '%'"),
        ("/café", "needs an ASCII path"),
    ],
)
def test_only_a_plain_literal_path_can_be_exempt(path: str, message: str) -> None:
    @http.get(path, check_host=False)
    async def probe(id: int = 0) -> dict[str, int]:
        return {}

    app = Hinoki()
    with pytest.raises(RegistrationError, match=message):
        app.include(probe)
    assert app.routes == ()


def resolve_user(data: object) -> Caller[str] | None:
    return None


@http.get("/by-parameter", check_host=False)
async def by_parameter(session: Session) -> dict[str, str]:
    return {}


@http.get("/by-access", access=Access(SessionAuth(resolve_user)), check_host=False)
async def by_access() -> dict[str, str]:
    return {}


@pytest.mark.parametrize("action", [by_parameter, by_access])
def test_an_action_that_reads_the_session_cannot_be_exempt(
    action: Callable[..., object],
) -> None:
    with pytest.raises(RegistrationError, match="reads the session"):
        Hinoki(include=[action])


@websocket("/{room}")
async def room(socket: WebSocket, room: str) -> None:
    await socket.send_text(room)


@pytest.mark.parametrize(
    "batches", [[[health, room]], [[health], [room]], [[room], [health]]]
)
def test_a_websocket_route_matching_the_path_is_refused(
    batches: list[list[Any]],
) -> None:
    app = Hinoki()
    *first, last = batches
    for batch in first:
        app.include(*batch)
    before = (app.routes, app.websockets)
    with pytest.raises(
        RegistrationError, match=r"also matched by WebSocket route \S*\broom,"
    ):
        app.include(*last)
    assert (app.routes, app.websockets) == before


class Note(Model, table="hx_note"):
    id: int = pk()


class NoteRead(Schema):
    id: int


def test_generated_actions_always_check_the_host() -> None:
    app = Hinoki(include=[crud(Note, path="/notes", read=NoteRead)])
    assert app.routes
    assert all(route.check_host for route in app.routes)


APP = "tests.projects.probeapp:create_app"


def test_routes_marks_the_exempt_action(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["routes", APP, "--format", "json"]) == 0
    rows = {r["path"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["/health"]["check_host"] is False
    assert rows["/info"]["check_host"] is True
    assert main(["routes", APP]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith("probeapp.health  any host")
    assert lines[1].endswith("probeapp.info")
    assert main(["routes", APP, "--lanes", "--path", "/health"]) == 0
    assert "probeapp.health  any host  [" in capsys.readouterr().out


def test_routes_marks_the_exempt_action_in_colour(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Style, "detect", lambda *_: Style(color=True, unicode=True))
    assert main(["routes", APP]) == 0
    first, second = capsys.readouterr().out.splitlines()
    assert "\x1b" in first and "any host" in first
    assert "any host" not in second


def test_check_lists_the_exempt_actions(capsys: pytest.CaptureFixture[str]) -> None:
    main(["check", APP, "--format", "json"])
    assert json.loads(capsys.readouterr().out)["host_exempt"] == [
        {
            "method": "GET",
            "path": "/health",
            "handler": "tests.projects.probeapp.health",
        }
    ]
    main(["check", APP])
    out = capsys.readouterr().out
    assert "Host-exempt actions:\n  GET /health (tests.projects.probeapp.health)" in out


def test_check_says_nothing_without_an_exempt_action(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["check", "tests.projects.publicapp:create_app", "--format", "json"])
    assert "host_exempt" not in json.loads(capsys.readouterr().out)
    main(["check", "tests.projects.publicapp:create_app"])
    assert "Host-exempt" not in capsys.readouterr().out
