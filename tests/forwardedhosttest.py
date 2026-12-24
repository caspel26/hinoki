"""``server.trust_forwarded_host``: ``X-Forwarded-Host`` from a trusted proxy only.

One table runs through both lanes (the ASGI pipeline and the Kiso server over a
real socket), so a row that differs between them is a defect. Every consumer of
the request host reads the same effective value: the ``allowed_hosts`` check,
``Request.host``, the HTTPS redirect, the session CSRF and cookie-auth origin
comparisons, the WebSocket origin rule and the application MCP.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from hinoki import Hinoki, http
from hinoki.access import Access
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.http import Request
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.proxy import build_proxy_policy
from hinoki.sessions import (
    MemorySessionStore,
    Session,
    SessionModule,
    SessionSettings,
)
from hinoki.settings import (
    AppSettings,
    SecuritySettings,
    ServerSettings,
    SettingsError,
)
from hinoki.wsgi import WSGIAdapter, WSGIStartupError
from tests.harness import Client, Feed, Sink
from tests.kisoservertest import fetch
from tests.websockettest import Client as SocketClient

PROXY = "10.1.2.3"
STRANGER = "203.0.113.9"
ALLOWED = ("app.example.com", "::1")
SECRET = b"t" * 32


@http.get("/info")
async def info(request: Request) -> dict[str, str]:
    return {"host": request.host, "scheme": request.scheme}


@http.post("/session/write")
async def write_session(session: Session) -> dict[str, bool]:
    session["value"] = "stored"
    return {"ok": True}


@http.get("/session/read")
async def read_session(session: Session) -> dict[str, str]:
    return {"csrf": session.csrf_token()}


@http.websocket("/live")
async def live(socket: http.WebSocket) -> None:
    await socket.send_text("hi")


def make_app(
    *,
    trusted: tuple[str, ...] = ("10.0.0.0/8",),
    forwarded: bool = True,
    **settings: Any,
) -> Hinoki:
    server = ServerSettings(trusted_proxies=trusted, trust_forwarded_host=forwarded)
    return Hinoki(
        include=[info, write_session, read_session, live],
        modules=[
            SessionModule(MemorySessionStore(), SessionSettings(csrf_secret=SECRET))
        ],
        settings=AppSettings(
            allowed_hosts=settings.pop("allowed_hosts", ALLOWED),
            server=server,
            **settings,
        ),
    )


Header = tuple[bytes, bytes]


def hosts(host: bytes | None, *forwarded: bytes) -> list[Header]:
    rows = [] if host is None else [(b"host", host)]
    return [*rows, *((b"x-forwarded-host", value) for value in forwarded)]


async def asgi_call(
    app: Hinoki,
    headers: list[Header],
    *,
    peer: str = PROXY,
    method: str = "GET",
    path: str = "/info",
    scheme: str = "http",
    body: bytes = b"",
) -> tuple[int, Any, dict[str, str]]:
    client = Client(app.asgi())
    assert await client.lifespan_event("startup") == "lifespan.startup.complete"
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "scheme": scheme,
        "client": (peer, 5000),
        "server": ("127.0.0.1", 8000),
    }
    sink = Sink()
    try:
        await client.adapter(scope, Feed({"type": "http.request", "body": body}), sink)
    finally:
        await client.lifespan_event("shutdown")
    start, end = sink.sent
    out = {k.decode(): v.decode() for k, v in start["headers"]}
    return start["status"], end["body"], out


@asynccontextmanager
async def serving(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


def asgi_lane(**settings: Any) -> Any:
    async def call(headers: list[Header]) -> tuple[int, Any]:
        status, body, _ = await asgi_call(make_app(**settings), headers)
        return status, body

    return call


def kiso_lane(**settings: Any) -> Any:
    async def call(headers: list[Header]) -> tuple[int, Any]:
        trusted = settings.get("trusted", ("127.0.0.1",))
        rest = {k: v for k, v in settings.items() if k != "trusted"}
        async with serving(make_app(trusted=trusted, **rest)) as port:
            raw = b"GET /info HTTP/1.1\r\n"
            for name, value in headers:
                raw += name + b": " + value + b"\r\n"
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(raw + b"\r\n")
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            status = int(head.split(b" ", 2)[1])
            length = 0
            for line in head.split(b"\r\n")[1:]:
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1])
            body = await asyncio.wait_for(reader.readexactly(length), 5)
            writer.close()
        return status, body

    return call


def lanes(**settings: Any) -> list[Any]:
    return [asgi_lane(**settings), kiso_lane(**settings)]


def host_of(body: Any) -> str:
    return str(json.loads(body)["host"])


# (id, headers, expected status, expected request.host or None)
TRUSTED_ROWS = [
    ("xfh replaces an unlisted host", hosts(b"svc.internal", b"app.example.com"), 200),
    ("upper case", hosts(b"svc.internal", b"APP.Example.COM"), 200),
    ("with a port", hosts(b"svc.internal", b"app.example.com:8443"), 200),
    ("trailing dot", hosts(b"svc.internal", b"app.example.com."), 200),
    ("surrounding blanks", hosts(b"svc.internal", b"  app.example.com "), 200),
    ("ipv6 with port", hosts(b"svc.internal", b"[::1]:8443"), 200),
    ("empty value falls back", hosts(b"app.example.com", b""), 200),
    ("garbage falls back", hosts(b"app.example.com", b"not a host"), 200),
    (
        "a comma list falls back",
        hosts(b"app.example.com", b"evil.example, app.example.com"),
        200,
    ),
    (
        "two headers fall back",
        hosts(b"app.example.com", b"app.example.com", b"app.example.com"),
        200,
    ),
    ("xfh not in allowed_hosts", hosts(b"app.example.com", b"evil.example"), 400),
    (
        "comma list and unlisted host",
        hosts(b"svc.internal", b"app.example.com, x.test"),
        400,
    ),
    (
        "two headers and unlisted host",
        hosts(b"svc.internal", b"app.example.com", b"app.example.com"),
        400,
    ),
    ("empty xfh and unlisted host", hosts(b"svc.internal", b""), 400),
]


@pytest.mark.parametrize(("name", "headers", "status"), TRUSTED_ROWS)
async def test_a_trusted_peer_table_on_asgi(
    name: str, headers: list[Header], status: int
) -> None:
    code, body = await asgi_lane()(headers)
    assert code == status, name
    if status == 200:
        assert host_of(body) != ""


@pytest.mark.parametrize(("name", "headers", "status"), TRUSTED_ROWS)
async def test_a_trusted_peer_table_on_kiso(
    name: str, headers: list[Header], status: int
) -> None:
    code, body = await kiso_lane()(headers)
    assert code == status, name
    if status == 200:
        assert host_of(body) != ""


@pytest.mark.parametrize("lane", lanes(), ids=["asgi", "kiso"])
async def test_the_handler_sees_the_forwarded_host(lane: Any) -> None:
    status, body = await lane(hosts(b"svc.internal", b"app.example.com:8443"))
    assert status == 200
    assert host_of(body) == "app.example.com:8443"


@pytest.mark.parametrize("lane", lanes(), ids=["asgi", "kiso"])
async def test_a_fallback_keeps_the_host_header(lane: Any) -> None:
    status, body = await lane(hosts(b"app.example.com", b"a.test, b.test"))
    assert (status, host_of(body)) == (200, "app.example.com")


async def test_without_a_host_header_asgi_uses_the_forwarded_host() -> None:
    app = make_app()
    status, body, _ = await asgi_call(app, hosts(None, b"app.example.com"))
    assert (status, host_of(body)) == (200, "app.example.com")
    assert (await asgi_call(app, hosts(None)))[0] == 400
    assert (await asgi_call(app, hosts(None, b"evil.example")))[0] == 400


async def test_without_a_host_header_kiso_follows_http_1_rules() -> None:
    # HTTP/1.1 needs one Host: the transport refuses it before any proxy logic.
    async with serving(make_app(trusted=("127.0.0.1",))) as port:
        for version, expected in (("1.1", 400), ("1.0", 200)):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"GET /info HTTP/{version}\r\nx-forwarded-host: app.example.com"
                "\r\nconnection: close\r\n\r\n".encode()
            )
            answer = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            assert int(answer.split(b" ", 2)[1]) == expected, version
            if expected == 200:
                assert b'"host":"app.example.com"' in answer


async def test_an_untrusted_peer_header_is_ignored_on_asgi() -> None:
    app = make_app()
    refused, _, _ = await asgi_call(
        app, hosts(b"svc.internal", b"app.example.com"), peer=STRANGER
    )
    assert refused == 400
    status, body, _ = await asgi_call(
        app, hosts(b"app.example.com", b"evil.example"), peer=STRANGER
    )
    assert (status, host_of(body)) == (200, "app.example.com")
    missing, _, _ = await asgi_call(app, hosts(None, b"app.example.com"), peer=STRANGER)
    assert missing == 400


async def test_an_untrusted_peer_header_is_ignored_on_kiso() -> None:
    # The test client connects from 127.0.0.1, which is not a listed proxy here.
    lane = kiso_lane(trusted=("10.0.0.0/8",))
    assert (await lane(hosts(b"svc.internal", b"app.example.com")))[0] == 400
    status, body = await lane(hosts(b"app.example.com", b"evil.example"))
    assert (status, host_of(body)) == (200, "app.example.com")
    assert (await lane(hosts(None, b"app.example.com")))[0] == 400


@pytest.mark.parametrize("lane", lanes(forwarded=False), ids=["asgi", "kiso"])
async def test_the_header_is_ignored_while_the_setting_is_off(lane: Any) -> None:
    # Both lanes treat 127.0.0.1 / 10.1.2.3 as trusted; the setting is off.
    status, _ = await lane(hosts(b"svc.internal", b"app.example.com"))
    assert status == 400
    status, body = await lane(hosts(b"app.example.com", b"evil.example"))
    assert (status, host_of(body)) == (200, "app.example.com")


def test_the_setting_needs_a_trusted_proxy_to_trust() -> None:
    with pytest.raises(SettingsError, match="trust_forwarded_host"):
        AppSettings.load(
            prefix="APP_", env={"APP_SERVER__TRUST_FORWARDED_HOST": "true"}
        )
    settings = AppSettings.load(
        prefix="APP_",
        env={
            "APP_SERVER__TRUST_FORWARDED_HOST": "true",
            "APP_SERVER__TRUSTED_PROXIES": "10.0.0.0/8",
        },
    )
    assert settings.server.trust_forwarded_host is True
    assert ServerSettings().trust_forwarded_host is False


def test_the_native_policy_resolves_one_valid_value_only() -> None:
    policy = build_proxy_policy(["10.0.0.0/8"], forwarded_host=True)
    one = [(b"x-forwarded-host", b"App.Example.com:8443")]
    assert policy.resolve_host(PROXY, one) == ("App.Example.com:8443", None)
    assert policy.resolve_host(STRANGER, one) == (None, None)
    assert policy.resolve_host(None, one) == (None, None)
    assert policy.resolve_host(PROXY, []) == (None, None)
    twice = one + one
    assert policy.resolve_host(PROXY, twice) == (None, "repeated")
    for bad in (b"", b"a.test, b.test", b"a b", b"caf\xc3\xa9.test", b"a.test/x"):
        found = policy.resolve_host(PROXY, [(b"x-forwarded-host", bad)])
        assert found == (None, "invalid"), bad
    off = build_proxy_policy(["10.0.0.0/8"])
    assert off.resolve_host(PROXY, one) == (None, None)


# The consumers of the host, one by one, on the ASGI lane.


async def test_the_https_redirect_uses_the_forwarded_host() -> None:
    app = make_app(security=SecuritySettings(redirect_https=True))
    status, _, headers = await asgi_call(
        app, hosts(b"svc.internal", b"app.example.com"), path="/info"
    )
    assert status == 308
    assert headers["location"] == "https://app.example.com/info"
    ignored, _, plain = await asgi_call(
        app, hosts(b"app.example.com", b"evil.example"), peer=STRANGER
    )
    assert ignored == 308
    assert plain["location"] == "https://app.example.com/info"


async def test_the_https_redirect_answers_the_same_on_kiso() -> None:
    security = SecuritySettings(redirect_https=True)
    async with serving(make_app(trusted=("127.0.0.1",), security=security)) as port:
        answer = await fetch(
            port,
            "GET",
            "/info",
            "x-forwarded-host: app.example.com\r\n",
            "svc.internal",
        )
    assert answer.status == 308
    assert answer.header("location") == "https://app.example.com/info"
    async with serving(make_app(trusted=("10.0.0.0/8",), security=security)) as port:
        ignored = await fetch(
            port,
            "GET",
            "/info",
            "x-forwarded-host: evil.example\r\n",
            "app.example.com",
        )
    assert ignored.status == 308
    assert ignored.header("location") == "https://app.example.com/info"


async def session_cookie(app: Hinoki) -> tuple[str, str]:
    """A session cookie and its CSRF token, made through a trusted proxy."""
    first = hosts(b"app.example.com")
    _, _, head = await asgi_call(app, first, method="POST", path="/session/write")
    cookie = head["set-cookie"].split(";", 1)[0]
    _, body, _ = await asgi_call(
        app, [*first, (b"cookie", cookie.encode())], path="/session/read"
    )
    return cookie, json.loads(body)["csrf"]


async def test_the_session_csrf_origin_compares_with_the_forwarded_host() -> None:
    app = make_app()
    cookie, token = await session_cookie(app)

    def post(origin: str, *forwarded: bytes, peer: str = PROXY) -> Any:
        headers = [
            *hosts(b"svc.internal", *forwarded),
            (b"cookie", cookie.encode()),
            (b"origin", origin.encode()),
            (b"x-csrf-token", token.encode()),
        ]
        return asgi_call(app, headers, peer=peer, method="POST", path="/session/write")

    same, _, _ = await post("http://app.example.com", b"app.example.com")
    # The proxy-supplied host is not allowed unless forwarded: Host is "svc".
    assert same == 200
    assert (await post("http://svc.internal", b"app.example.com"))[0] == 403
    # An untrusted peer's header never makes an origin same-site (and its Host
    # is refused first).
    assert (await post("http://app.example.com", b"app.example.com", peer=STRANGER))[
        0
    ] == 400


async def test_the_websocket_origin_rule_uses_the_forwarded_host_on_asgi() -> None:
    app = make_app()

    async def handshake(headers: list[Header], peer: str) -> bool:
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        await inbox.put({"type": "websocket.connect"})
        sent: list[str] = []

        async def send(message: dict[str, Any]) -> None:
            sent.append(message["type"])
            if message["type"] == "websocket.accept":
                await inbox.put({"type": "websocket.disconnect", "code": 1000})

        scope: Any = {
            "type": "websocket",
            "scheme": "ws",
            "path": "/live",
            "raw_path": b"/live",
            "query_string": b"",
            "headers": headers,
            "client": (peer, 5000),
            "server": ("127.0.0.1", 8000),
            "asgi": {"version": "3.0"},
            "subprotocols": [],
        }
        client = Client(app.asgi())
        assert await client.lifespan_event("startup") == "lifespan.startup.complete"
        try:
            await asyncio.wait_for(client.adapter(scope, inbox.get, send), 5)
        finally:
            await client.lifespan_event("shutdown")
        return "websocket.accept" in sent

    origin = (b"origin", b"http://app.example.com")
    forwarded = [*hosts(b"svc.internal", b"app.example.com"), origin]
    assert await handshake(forwarded, PROXY) is True
    assert await handshake(forwarded, STRANGER) is False  # host not allowed
    wrong = [*hosts(b"svc.internal", b"app.example.com"), (b"origin", b"http://x.test")]
    assert await handshake(wrong, PROXY) is False


async def test_the_websocket_origin_rule_uses_the_forwarded_host_on_kiso() -> None:
    app = make_app(trusted=("127.0.0.1",))
    async with serving(app) as port:
        accepted = await SocketClient.open(
            port,
            "/live",
            headers={
                "x-forwarded-host": "app.example.com",
                "origin": "http://app.example.com",
            },
        )
        accepted.writer.close()
        wrong = await SocketClient.open(
            port,
            "/live",
            headers={"x-forwarded-host": "app.example.com", "origin": "http://x.test"},
        )
        wrong.writer.close()
    assert accepted.status == 101
    assert wrong.status != 101


async def test_the_mcp_tool_call_carries_the_effective_host() -> None:
    app = make_app()
    app.include(*expose_as_mcp(app, tools=["*.info"], access=None, public=True))
    headers = [
        *hosts(b"svc.internal", b"app.example.com"),
        (b"content-type", b"application/json"),
    ]

    async def rpc(method: str, params: dict[str, Any]) -> Any:
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        status, body, _ = await asgi_call(
            app,
            headers,
            method="POST",
            path="/mcp",
            body=json.dumps(message).encode(),
        )
        assert status == 200, body
        return json.loads(body)["result"]

    name = (await rpc("tools/list", {}))["tools"][0]["name"]
    result = await rpc("tools/call", {"name": name, "arguments": {}})
    assert not result["isError"]
    assert json.loads(result["content"][0]["text"])["host"] == "app.example.com"


@pytest.mark.parametrize("control", ["\x0b", "\x1c", "\x1f"])
def test_a_value_with_a_control_byte_is_not_a_host(control: str) -> None:
    policy = build_proxy_policy(("127.0.0.1/32",), forwarded_host=True)
    for value in (control + "app.example.com", "app.example.com" + control):
        host, warning = policy.resolve_host(
            "127.0.0.1", [(b"x-forwarded-host", value.encode())]
        )
        assert host is None
        assert warning is not None


def test_the_wsgi_adapter_refuses_the_setting() -> None:
    with pytest.raises(WSGIStartupError, match="trust_forwarded_host"):
        WSGIAdapter(make_app()).start()
    with pytest.raises(WSGIStartupError, match="trusted_proxies"):
        WSGIAdapter(make_app(forwarded=False)).start()
    adapter = WSGIAdapter(make_app(trusted=(), forwarded=False))
    adapter.start()
    adapter.close()


class SeesHost(BaseAuth[None]):
    """Names the caller after the ``Host`` it was shown."""

    async def authenticate(self, credentials: Credentials) -> Caller[None] | None:
        host = credentials.headers.get("host", "")
        seen_hosts.append(host)
        return Caller(host, None)


seen_hosts: list[str] = []


@http.get("/guarded", access=Access(SeesHost()))
async def guarded() -> str:
    return "ok"


@http.websocket("/guarded-live", access=Access(SeesHost()))
async def guarded_live(socket: http.WebSocket) -> None:
    await socket.send_text("hi")


async def test_authentication_on_kiso_reads_the_forwarded_host() -> None:
    server = ServerSettings(trusted_proxies=("127.0.0.1",), trust_forwarded_host=True)
    app = Hinoki(
        include=[guarded, guarded_live],
        settings=AppSettings(allowed_hosts=ALLOWED, server=server),
    )
    forwarded = {"x-forwarded-host": "app.example.com"}
    seen_hosts.clear()
    async with serving(app) as port:
        answer = await fetch(
            port,
            "GET",
            "/guarded",
            extra="x-forwarded-host: app.example.com\r\n",
            host="svc.internal",
        )
        socket = await SocketClient.open(port, "/guarded-live", headers=forwarded)
        socket.writer.close()
    assert (answer.status, socket.status) == (200, 101)
    assert seen_hosts == ["app.example.com", "app.example.com"]
