"""``server.forwarded_headers = "forwarded"``: RFC 7239 ``Forwarded``, trusted peers.

One table runs through both lanes (the ASGI pipeline and the Kiso server over a
real socket), so a row that differs between them is a defect. The header is read
from the raw values in Rust on both lanes; an unacceptable header from a trusted
peer is answered ``400 bad_forwarded`` and never attributed to the proxy.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, http
from hinoki.access import Access
from hinoki.admin import Admin
from hinoki.admin.users import migrations_path
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.db import Database, DatabaseModule
from hinoki.http import Request
from hinoki.orm import migrator, use_database
from hinoki.runtime.proxy import build_proxy_policy, effective_client
from hinoki.settings import (
    AdminSettings,
    AppSettings,
    SecuritySettings,
    ServerSettings,
    SettingsError,
)
from hinoki.wsgi import WSGIAdapter, WSGIStartupError
from tests.adminloginflowtest import FORM, SECRET, accounts, form
from tests.forwardedhosttest import (
    ALLOWED,
    PROXY,
    STRANGER,
    Header,
    SeesHost,
    asgi_call,
    seen_hosts,
    serving,
)
from tests.harness import Client
from tests.kisoservertest import fetch
from tests.runtime.harness import free_port
from tests.websockettest import Client as SocketClient

TRUSTED = ("10.0.0.0/8", "127.0.0.1")


@http.get("/info")
async def info(request: Request) -> dict[str, str]:
    client = request.client[0] if request.client else ""
    return {"host": request.host, "scheme": request.scheme, "client": client}


@http.get("/guarded", access=Access(SeesHost()))
async def guarded() -> str:
    return "ok"


@http.websocket("/live")
async def live(socket: http.WebSocket) -> None:
    await socket.send_text("hi")


def make_app(
    *,
    family: str = "forwarded",
    trusted: tuple[str, ...] = TRUSTED,
    host: bool = True,
    **settings: Any,
) -> Hinoki:
    server = ServerSettings(
        trusted_proxies=trusted,
        trust_forwarded_host=host,
        forwarded_headers=family,  # type: ignore[arg-type]
    )
    return Hinoki(
        include=[info, guarded, live],
        settings=AppSettings(
            allowed_hosts=settings.pop("allowed_hosts", ALLOWED),
            server=server,
            **settings,
        ),
    )


def fwd(host: bytes | None, *values: bytes, name: bytes = b"forwarded") -> list[Header]:
    rows = [] if host is None else [(b"host", host)]
    return [*rows, *((name, value) for value in values)]


async def asgi_lane(headers: list[Header], **settings: Any) -> tuple[int, bytes]:
    status, body, _ = await asgi_call(make_app(**settings), headers)
    return status, body


async def kiso_lane(
    headers: list[Header], peer_net: str = "127.0.0.1", **settings: Any
) -> tuple[int, bytes]:
    async with serving(make_app(**settings)) as port:
        raw = b"GET /info HTTP/1.1\r\n"
        for name, value in headers:
            raw += name + b": " + value + b"\r\n"
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(raw + b"\r\n")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        length = 0
        for line in head.split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        body = await asyncio.wait_for(reader.readexactly(length), 5)
        writer.close()
    return int(head.split(b" ", 2)[1]), body


LANES = [asgi_lane, kiso_lane]
LANE_IDS = ["asgi", "kiso"]
GOOD = b"for=192.0.2.60;proto=https;host=app.example.com"
FORGED = b"for=6.6.6.6;proto=http;host=evil.example"
MANY = b",".join([b"for=192.0.2.60"] * 33)

# (id, headers, status, expected host when 200)
ROWS: list[tuple[str, list[Header], int, str | None]] = [
    ("token host", fwd(b"svc.internal", GOOD), 200, "app.example.com"),
    ("case", fwd(b"svc.internal", b"host=APP.Example.COM"), 200, "APP.Example.COM"),
    (
        "quoted host with a port",
        fwd(b"svc.internal", b'host="app.example.com:8443"'),
        200,
        "app.example.com:8443",
    ),
    (
        "trailing dot",
        fwd(b"svc.internal", b'host="app.example.com."'),
        200,
        "app.example.com.",
    ),
    ("quoted ipv6 host", fwd(b"svc.internal", b'host="[::1]:8443"'), 200, "[::1]:8443"),
    (
        "no host= keeps Host",
        fwd(b"app.example.com", b"for=192.0.2.60"),
        200,
        "app.example.com",
    ),
    ("no host= and unlisted Host", fwd(b"svc.internal", b"for=192.0.2.60"), 400, None),
    ("host= not allowed", fwd(b"app.example.com", b"host=evil.example"), 400, None),
    (
        "forged element left of the proxy's",
        fwd(b"svc.internal", FORGED + b", " + GOOD + b", for=10.1.2.3"),
        200,
        "app.example.com",
    ),
    (
        "two headers are one list",
        fwd(b"svc.internal", FORGED, GOOD + b";by=x", b"for=10.1.2.3"),
        200,
        "app.example.com",
    ),
    (
        "only a forged element",
        fwd(b"app.example.com", FORGED + b", for=10.1.2.3"),
        400,
        None,
    ),
    (
        "x-forwarded-host is ignored",
        fwd(b"svc.internal", b"app.example.com", name=b"x-forwarded-host"),
        400,
        None,
    ),
]

REFUSED: list[tuple[str, list[Header]]] = [
    ("unterminated quote", fwd(b"app.example.com", b'for=192.0.2.60;by="abc')),
    ("unquoted for with a port", fwd(b"app.example.com", b"for=192.0.2.60:8080")),
    ("unquoted ipv6", fwd(b"app.example.com", b"for=[2001:db8::1]")),
    (
        "unquoted host with a port",
        fwd(b"app.example.com", b"host=app.example.com:8443"),
    ),
    ("repeated parameter", fwd(b"app.example.com", b"proto=http;proto=https")),
    ("bad proto", fwd(b"app.example.com", b"proto=ftp")),
    ("bad for", fwd(b"app.example.com", b"for=bogus")),
    ("bad host", fwd(b"app.example.com", b'host="a b"')),
    ("blank around semicolon", fwd(b"app.example.com", b"for=192.0.2.60; proto=https")),
    ("empty value", fwd(b"app.example.com", b"")),
    ("33 elements", fwd(b"app.example.com", MANY)),
    (
        "17 parameters in one element",
        fwd(
            b"app.example.com",
            b";".join([b"for=192.0.2.60"] + [b"x%d=1" % i for i in range(16)]),
        ),
    ),
    (
        "a quoted string spanning two headers",
        # Joined with a comma it would be one valid element (`by="a, / b"`).
        fwd(b"app.example.com", b'for=192.0.2.60;by="a', b'/ b";host=app.example.com'),
    ),
]


@pytest.mark.parametrize(("name", "headers", "status", "host"), ROWS)
@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_a_trusted_peer_table(
    lane: Any, name: str, headers: list[Header], status: int, host: str | None
) -> None:
    code, body = await lane(headers)
    assert code == status, name
    if status == 200:
        assert json.loads(body)["host"] == host, name
    else:
        assert b"disallowed_host" in body, name
        assert b"bad_forwarded" not in body, name


@pytest.mark.parametrize(("name", "headers"), REFUSED)
@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_an_unacceptable_header_is_refused_not_attributed(
    lane: Any, name: str, headers: list[Header]
) -> None:
    code, body = await lane(headers)
    assert code == 400, name
    assert b"bad_forwarded" in body, name


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_the_refusal_applies_without_trusting_the_host(lane: Any) -> None:
    code, body = await lane(fwd(b"app.example.com", b"for=192.0.2.60:80"), host=False)
    assert (code, b"bad_forwarded" in body) == (400, True)
    code, body = await lane(fwd(b"app.example.com", FORGED), host=False)
    assert (code, json.loads(body)["host"]) == (200, "app.example.com")


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_scheme_and_client_come_from_the_boundary_element(lane: Any) -> None:
    status, body = await lane(
        fwd(b"svc.internal", FORGED + b", " + GOOD + b", for=10.0.0.9")
    )
    assert status == 200
    seen = json.loads(body)
    assert (seen["scheme"], seen["client"]) == ("https", "192.0.2.60")
    status, body = await lane(fwd(b"app.example.com", b"for=unknown;proto=https"))
    assert status == 200
    assert json.loads(body)["scheme"] == "https"


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_the_other_family_is_ignored(lane: Any) -> None:
    headers = [
        (b"host", b"app.example.com"),
        (b"x-forwarded-host", b"evil.example"),
        (b"x-forwarded-proto", b"https"),
        (b"x-forwarded-for", b"6.6.6.6"),
    ]
    status, body = await lane(headers)
    seen = json.loads(body)
    assert status == 200
    assert (seen["host"], seen["scheme"]) == ("app.example.com", "http")
    assert seen["client"] in {PROXY, "127.0.0.1"}  # the socket peer, not 6.6.6.6
    # And the default family ignores Forwarded, even a malformed one.
    status, body = await lane(
        fwd(b"app.example.com", GOOD, b"for=:"), family="x-forwarded"
    )
    seen = json.loads(body)
    assert (status, seen["host"], seen["scheme"]) == (200, "app.example.com", "http")


@pytest.mark.parametrize("family", ["forwarded", "x-forwarded"])
async def test_a_stranger_cannot_spoof_either_family_on_asgi(family: str) -> None:
    app = make_app(family=family)
    for headers in (
        fwd(b"app.example.com", FORGED),
        fwd(b"app.example.com", b"evil.example", name=b"x-forwarded-host"),
    ):
        status, body, _ = await asgi_call(app, headers, peer=STRANGER)
        seen = json.loads(body)
        assert (status, seen["host"], seen["scheme"]) == (
            200,
            "app.example.com",
            "http",
        )
        assert seen["client"] == STRANGER
    status, body, _ = await asgi_call(app, fwd(b"svc.internal", GOOD), peer=STRANGER)
    assert (status, b"disallowed_host" in body) == (400, True)
    # Not even a malformed header is an error from a peer that is not a proxy.
    status, _, _ = await asgi_call(
        app, fwd(b"app.example.com", b"for=1.2.3.4:80"), peer=STRANGER
    )
    assert status == 200


@pytest.mark.parametrize("family", ["forwarded", "x-forwarded"])
async def test_a_stranger_cannot_spoof_either_family_on_kiso(family: str) -> None:
    # The client connects from 127.0.0.1, which is not a listed proxy here.
    for headers in (
        fwd(b"app.example.com", FORGED),
        fwd(b"app.example.com", b"evil.example", name=b"x-forwarded-host"),
        fwd(b"app.example.com", b"for=1.2.3.4:80"),
    ):
        status, body = await kiso_lane(headers, family=family, trusted=("10.0.0.0/8",))
        seen = json.loads(body)
        assert (status, seen["host"], seen["scheme"]) == (
            200,
            "app.example.com",
            "http",
        )
        assert seen["client"] == "127.0.0.1"
    status, body = await kiso_lane(
        fwd(b"svc.internal", GOOD), family=family, trusted=("10.0.0.0/8",)
    )
    assert (status, b"disallowed_host" in body) == (400, True)


async def test_the_https_redirect_and_hsts_follow_proto_on_kiso() -> None:
    security = SecuritySettings(redirect_https=True, hsts_seconds=60)
    app = make_app(trusted=("127.0.0.1",), security=security)
    async with serving(app) as port:
        plain = await fetch(
            port,
            "GET",
            "/info",
            "forwarded: proto=http;host=app.example.com\r\n",
            "svc.internal",
        )
        secure = await fetch(
            port,
            "GET",
            "/info",
            "forwarded: proto=https;host=app.example.com\r\n",
            "svc.internal",
        )
        missing = await fetch(
            port, "GET", "/nope", "forwarded: proto=https\r\n", "app.example.com"
        )
        refused = await fetch(
            port, "GET", "/info", "forwarded: proto=ftp\r\n", "app.example.com"
        )
        unproxied = await fetch(port, "GET", "/nope", "", "app.example.com")
    assert plain.status == 308
    assert plain.header("location") == "https://app.example.com/info"
    assert secure.status == 200
    assert "strict-transport-security" in dict(secure.headers)
    assert missing.status == 404
    assert "strict-transport-security" in dict(missing.headers)
    assert refused.status == 400
    assert unproxied.status == 308


async def test_the_https_redirect_uses_the_forwarded_host_on_asgi() -> None:
    app = make_app(security=SecuritySettings(redirect_https=True))
    status, _, headers = await asgi_call(
        app, fwd(b"svc.internal", b"proto=http;host=app.example.com")
    )
    assert status == 308
    assert headers["location"] == "https://app.example.com/info"
    status, _, _ = await asgi_call(
        app, fwd(b"svc.internal", b"proto=https;host=app.example.com")
    )
    assert status == 200


async def test_native_authentication_reads_the_forwarded_host() -> None:
    app = make_app(trusted=("127.0.0.1",))
    seen_hosts.clear()
    async with serving(app) as port:
        answer = await fetch(
            port,
            "GET",
            "/guarded",
            extra=f"forwarded: host={'app.example.com'}\r\n",
            host="svc.internal",
        )
        socket = await SocketClient.open(
            port,
            "/live",
            headers={
                "forwarded": "host=app.example.com",
                "origin": "http://app.example.com",
            },
        )
        socket.writer.close()
        wrong = await SocketClient.open(
            port,
            "/live",
            headers={"forwarded": "host=app.example.com", "origin": "http://x.test"},
        )
        wrong.writer.close()
        bad = await SocketClient.open(
            port, "/live", headers={"forwarded": "host=app.example.com:80"}
        )
        bad.writer.close()
    assert (answer.status, socket.status) == (200, 101)
    assert wrong.status != 101
    assert bad.status == 400
    assert seen_hosts == ["app.example.com"]


async def test_the_asgi_websocket_handshake_is_refused_for_a_bad_header() -> None:
    app = make_app()

    async def accepted(value: bytes) -> bool:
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
            "headers": [
                (b"host", b"app.example.com"),
                (b"origin", b"http://app.example.com"),
                (b"forwarded", value),
            ],
            "client": (PROXY, 5000),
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

    assert await accepted(b"host=app.example.com") is True
    assert await accepted(b"host=app.example.com:80") is False


def test_the_native_policy_reads_the_raw_values() -> None:
    policy = build_proxy_policy(["10.0.0.0/8"], forwarded_host=True, family="forwarded")
    assert policy.reads_forwarded()
    one = [(b"forwarded", b"for=192.0.2.60;proto=https;host=App.example.com")]
    assert policy.resolve(PROXY, one) == (True, "https", "192.0.2.60", None, None)
    assert policy.resolve_host(PROXY, one) == ("App.example.com", None)
    assert policy.resolve_client(PROXY, one) == (True, "192.0.2.60", None)
    assert policy.resolve(STRANGER, one) == (False, None, None, None, None)
    assert policy.resolve_host(STRANGER, one) == (None, None)
    assert policy.resolve(PROXY, []) == (True, None, None, None, None)
    # Two lines are two lists parsed apart: a quote cannot span them.
    spanning = [(b"forwarded", b'by="a'), (b"forwarded", b'b";proto=https')]
    assert policy.resolve(PROXY, spanning)[3] == "invalid"
    assert policy.resolve_host(PROXY, spanning) == (None, "invalid")
    for control in (b"\x01", b"\x7f", b"\xc3\xa9"):
        value = [(b"forwarded", b"for=192.0.2.60" + control)]
        assert policy.resolve(PROXY, value)[3] == "invalid", control
    x_family = build_proxy_policy(["10.0.0.0/8"], forwarded_host=True)
    assert not x_family.reads_forwarded()
    assert x_family.resolve(PROXY, one) == (True, None, None, None, None)
    with pytest.raises(ValueError, match="family"):
        build_proxy_policy(["10.0.0.0/8"], family="nope")


def test_an_unacceptable_forwarded_never_names_the_proxy_as_the_client() -> None:
    policy = build_proxy_policy(["10.0.0.0/8"], family="forwarded")
    peer = (PROXY, 5000)
    good = [(b"forwarded", b"for=192.0.2.60")]
    bad = [(b"forwarded", b"for=192.0.2.60:80")]
    assert effective_client(peer, good, policy) == ("192.0.2.60", 0)
    assert effective_client(peer, bad, policy) is None
    # A stranger is not a proxy: its header is never read, so it is the client.
    assert effective_client((STRANGER, 5000), bad, policy) == (STRANGER, 5000)
    # The default family only ignores a bad header and keeps the peer.
    x_family = build_proxy_policy(["10.0.0.0/8"])
    assert effective_client(peer, [(b"x-forwarded-for", b"nope")], x_family) == peer


def test_an_ipv4_mapped_hop_is_a_trusted_ipv4_hop() -> None:
    policy = build_proxy_policy(["10.0.0.0/8"], family="forwarded")
    chain = [(b"forwarded", b'for=192.0.2.60, for="[::ffff:10.0.0.9]"')]
    assert policy.resolve_client(PROXY, chain) == (True, "192.0.2.60", None)
    x_policy = build_proxy_policy(["10.0.0.0/8"])
    xff = [(b"x-forwarded-for", b"192.0.2.60, ::ffff:10.0.0.9")]
    assert x_policy.resolve_client(PROXY, xff) == (True, "192.0.2.60", None)
    # The socket peer itself is still matched as written (fails closed).
    assert x_policy.resolve_client("::ffff:10.1.2.3", xff)[0] is False


def test_the_setting_accepts_two_values_only() -> None:
    assert ServerSettings().forwarded_headers == "x-forwarded"
    settings = AppSettings.load(
        prefix="APP_",
        env={
            "APP_SERVER__FORWARDED_HEADERS": "forwarded",
            "APP_SERVER__TRUSTED_PROXIES": "10.0.0.0/8",
        },
    )
    assert settings.server.forwarded_headers == "forwarded"
    with pytest.raises(SettingsError, match="FORWARDED_HEADERS"):
        AppSettings.load(prefix="APP_", env={"APP_SERVER__FORWARDED_HEADERS": "x"})


async def test_the_family_without_a_proxy_warns_at_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="hinoki.runtime")
    client = Client(make_app(trusted=(), host=False).asgi())
    await client.lifespan_event("startup")
    await client.lifespan_event("shutdown")
    assert any("forwarded_headers" in record.getMessage() for record in caplog.records)
    caplog.clear()
    quiet = Client(make_app().asgi())
    await quiet.lifespan_event("startup")
    await quiet.lifespan_event("shutdown")
    assert not any("forwarded_headers" in r.getMessage() for r in caplog.records)


def wsgi_call(
    adapter: WSGIAdapter, forwarded: str, peer: str = PROXY
) -> tuple[str, Any]:
    seen: dict[str, Any] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        seen["status"] = status

    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/info",
        "QUERY_STRING": "",
        "SERVER_NAME": "t",
        "SERVER_PORT": "80",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(b""),
        "HTTP_HOST": "svc.internal",
        "HTTP_FORWARDED": forwarded,
        "REMOTE_ADDR": peer,
    }
    payload = b"".join(adapter(environ, start_response))
    return seen["status"], json.loads(payload)


def test_wsgi_reads_two_joined_forwarded_headers_as_one_list() -> None:
    adapter = WSGIAdapter(make_app())
    try:
        # A WSGI server joins repeated headers with a comma (PEP 3333 leaves it open).
        joined = FORGED.decode() + "," + GOOD.decode() + ", for=10.1.2.3"
        status, body = wsgi_call(adapter, joined)
        assert status.startswith("200")
        assert (body["host"], body["scheme"], body["client"]) == (
            "app.example.com",
            "https",
            "192.0.2.60",
        )
        status, body = wsgi_call(adapter, joined, peer=STRANGER)
        assert status.startswith("400")  # its own Host is not allowed
        status, body = wsgi_call(adapter, "for=1.2.3.4:80")
        assert status.startswith("400")
        assert "bad_forwarded" in json.dumps(body)
    finally:
        adapter.close()


def test_wsgi_refuses_the_x_family_only() -> None:
    with pytest.raises(WSGIStartupError, match="trust_forwarded_host"):
        WSGIAdapter(make_app(family="x-forwarded")).start()
    adapter = WSGIAdapter(make_app(family="forwarded"))
    adapter.start()
    adapter.close()


def test_a_real_wsgi_server_joins_repeated_forwarded_lines() -> None:
    port = free_port()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "granian",
            "--interface",
            "wsgi",
            "--port",
            str(port),
            "--no-log",
            "tests.runtime.forwardedwsgiapp:wsgi_app",
        ],
        cwd=Path(__file__).resolve().parent.parent,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    def get(*lines: str) -> tuple[int, Any]:
        raw = "GET /info HTTP/1.1\r\nHost: svc.internal\r\nConnection: close\r\n"
        raw += "".join(f"Forwarded: {line}\r\n" for line in lines) + "\r\n"
        with socket.create_connection(("127.0.0.1", port), 5) as sock:
            sock.sendall(raw.encode())
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split(b" ", 2)[1]), json.loads(body)

    try:
        deadline = time.monotonic() + 15
        while True:  # the host is refused until the first request names it
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "server did not start"
                time.sleep(0.1)
        status, seen = get(FORGED.decode(), GOOD.decode())
        assert status == 200
        assert (seen["host"], seen["scheme"], seen["client"]) == (
            "app.example.com",
            "https",
            "192.0.2.60",
        )
        assert get("for=1.2.3.4:80")[0] == 400
        # A quote opened on one line is closed on the next by the server's join
        # (`by="a, / b"` is one valid element), so WSGI answers 200 where Kiso
        # and ASGI answer 400 (the REFUSED table): the documented disparity.
        status, seen = get('for=192.0.2.60;by="a', '/ b";host=app.example.com')
        assert (status, seen["host"]) == (200, "app.example.com")
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


class CookieProvider(BaseAuth[None]):
    uses_cookie = True

    async def authenticate(self, credentials: Credentials) -> Caller[None] | None:
        return Caller("cookie", None) if "cookie" in credentials.headers else None


@http.delete("/cookie-resource", access=Access(CookieProvider()))
async def cookie_resource() -> dict[str, bool]:
    return {"removed": True}


async def test_cookie_auth_origin_compares_with_the_forwarded_host_on_kiso() -> None:
    app = Hinoki(
        include=[cookie_resource],
        settings=AppSettings(
            allowed_hosts=ALLOWED,
            server=ServerSettings(
                trusted_proxies=("127.0.0.1",),
                trust_forwarded_host=True,
                forwarded_headers="forwarded",
            ),
        ),
    )

    async def delete(origin: str, forwarded: str) -> int:
        extra = f"cookie: a=b\r\norigin: {origin}\r\nforwarded: {forwarded}\r\n"
        answer = await fetch(port, "DELETE", "/cookie-resource", extra, "svc.internal")
        return answer.status

    async with serving(app) as port:
        assert await delete("http://app.example.com", "host=app.example.com") == 200
        assert await delete("http://svc.internal", "host=app.example.com") == 403
        assert await delete("http://app.example.com", "host=app.example.com:80") == 400


async def test_trusting_the_host_with_any_allowed_host_warns_at_startup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="hinoki.runtime")
    wide = Hinoki(
        include=[info],
        settings=AppSettings(
            server=ServerSettings(
                trusted_proxies=("10.0.0.0/8",), trust_forwarded_host=True
            )
        ),
    )
    client = Client(wide.asgi())
    await client.lifespan_event("startup")
    await client.lifespan_event("shutdown")
    assert any("allowed_host" in record.getMessage() for record in caplog.records)
    caplog.clear()
    narrow = Client(make_app().asgi())
    await narrow.lifespan_event("startup")
    await narrow.lifespan_event("shutdown")
    assert not any("allowed_host" in r.getMessage() for r in caplog.records)


async def test_the_admin_csrf_origin_check_uses_the_forwarded_host(
    tmp_path: Path,
) -> None:
    url = f"sqlite://{tmp_path / 'admin.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    app = Hinoki(
        include=[Admin(users=accounts())],
        modules=[DatabaseModule(url, max_size=2)],
        settings=AppSettings(
            allowed_hosts=ALLOWED,
            admin=AdminSettings(secret=SECRET),
            server=ServerSettings(
                trusted_proxies=TRUSTED,
                trust_forwarded_host=True,
                forwarded_headers="forwarded",
            ),
        ),
    )
    behind = b"host=app.example.com"
    with use_database(database):
        status, page, _ = await asgi_call(
            app, fwd(b"svc.internal", behind), path="/admin/login"
        )
        assert status == 200
        found = re.search(r'name="csrf" value="([^"]+)"', str(page))
        assert found is not None
        csrf = found.group(1)

        async def sign_in(origin: bytes, forwarded: bytes) -> int:
            sent = [
                *fwd(b"svc.internal", forwarded),
                (b"origin", origin),
                (b"cookie", f"hinoki_csrf={csrf}".encode()),
                (b"content-type", FORM["content-type"].encode()),
            ]
            body = form(username="nobody", password="x" * 12, csrf=csrf)
            answer, _, _ = await asgi_call(
                app, sent, method="POST", path="/admin/login", body=body
            )
            return answer

        # The forwarded host is the one the browser's Origin must match.
        assert await sign_in(b"http://app.example.com", behind) != 403
        assert await sign_in(b"http://svc.internal", behind) == 403
        assert (
            await sign_in(b"http://app.example.com", b"host=app.example.com:80") == 400
        )
    database.close()
