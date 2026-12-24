"""WebSocket actions through the ASGI adapter (Granian and in-process drivers)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hinoki import API, Access, Caller, Hinoki, http
from hinoki.auth import BearerAuth
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.asgi import ASGIAdapter
from hinoki.runtime.asgisocket import ASGITransport
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient


@http.websocket("/echo/{name}", origins=["https://app.example"], max_message_bytes=8)
async def echo(name: str, socket: http.WebSocket) -> None:
    async for message in socket:
        await socket.send_text(f"{name}:{message}")


class Nobody(BearerAuth[str]):
    def resolve_token(self, token: str) -> Caller[str] | None:
        return None


@http.websocket("/private", access=Access(Nobody()))
async def private(socket: http.WebSocket) -> None:
    raise AssertionError("an unauthenticated client must not reach the handler")


@http.websocket("/boom")
async def boom(socket: http.WebSocket) -> None:
    raise RuntimeError("handler failed")


class Peer:
    """The server side of an ASGI websocket connection, scripted by the test."""

    def __init__(self, path: str, headers: list[tuple[bytes, bytes]]) -> None:
        self.scope = {
            "type": "websocket",
            "path": path,
            "query_string": b"",
            "headers": [(b"host", b"testserver"), *headers],
            "subprotocols": [],
        }
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send(self, event: dict[str, Any]) -> None:
        self.sent.append(event)


async def run(
    peer: Peer, *incoming: dict[str, Any], settings: AppSettings | None = None
) -> list[dict[str, Any]]:
    app = Hinoki(settings=settings) if settings else Hinoki()
    app.include(echo, boom, private)
    for event in incoming:
        peer.inbox.put_nowait(event)
    async with ASGIClient(app) as client:
        await asyncio.wait_for(client.adapter(peer.scope, peer.receive, peer.send), 5)
    return peer.sent


def connect() -> dict[str, Any]:
    return {"type": "websocket.connect"}


def text(value: str) -> dict[str, Any]:
    return {"type": "websocket.receive", "text": value}


async def test_messages_flow_and_the_handler_closes_normally() -> None:
    sent = await run(
        Peer("/echo/a", []),
        connect(),
        text("hi"),
        {"type": "websocket.disconnect", "code": 1000},
    )
    assert sent[0]["type"] == "websocket.accept"
    assert sent[1] == {"type": "websocket.send", "text": "a:hi"}


async def test_an_unknown_path_is_refused_before_accept() -> None:
    sent = await run(Peer("/nowhere", []), connect())
    assert [event["type"] for event in sent] == ["websocket.close"]


async def test_a_known_websocket_is_refused_before_lifespan_startup() -> None:
    app = Hinoki(include=[echo])
    adapter = ASGIAdapter(app)
    peer = Peer("/echo/a", [])
    peer.inbox.put_nowait(connect())
    await adapter(peer.scope, peer.receive, peer.send)
    assert [event["type"] for event in peer.sent] == ["websocket.close"]


async def test_a_foreign_origin_is_refused_and_a_listed_one_accepted() -> None:
    refused = await run(
        Peer("/echo/a", [(b"origin", b"https://evil.example")]), connect()
    )
    assert [event["type"] for event in refused] == ["websocket.close"]
    accepted = await run(
        Peer("/echo/a", [(b"origin", b"https://app.example")]),
        connect(),
        {"type": "websocket.disconnect", "code": 1000},
    )
    assert accepted[0]["type"] == "websocket.accept"


async def test_a_double_encoded_path_does_not_reach_another_route() -> None:
    peer = Peer("/echo/..%2fprivate", [])
    peer.scope["raw_path"] = b"/echo/..%252fprivate"
    peer.scope["path"] = "/echo/..%2fprivate"
    sent = await run(peer, connect(), {"type": "websocket.disconnect", "code": 1000})
    assert sent[0]["type"] == "websocket.accept"
    assert sent[1:] == []  # the handler saw one segment, not two


async def test_the_origin_must_match_the_scheme_of_the_connection() -> None:
    plain = Peer("/echo/a", [(b"origin", b"http://testserver")])
    plain.scope["scheme"] = "wss"
    assert [e["type"] for e in await run(plain, connect())] == ["websocket.close"]
    secure = Peer("/echo/a", [(b"origin", b"https://testserver")])
    secure.scope["scheme"] = "wss"
    sent = await run(secure, connect(), {"type": "websocket.disconnect", "code": 1000})
    assert sent[0]["type"] == "websocket.accept"


async def test_repeated_origin_or_host_is_refused_even_for_an_explicit_origin() -> None:
    origin = Peer(
        "/echo/a",
        [
            (b"host", b"testserver"),
            (b"origin", b"https://app.example"),
            (b"origin", b"https://app.example"),
        ],
    )
    assert [event["type"] for event in await run(origin, connect())] == [
        "websocket.close"
    ]
    host = Peer(
        "/echo/a",
        [
            (b"host", b"testserver"),
            (b"host", b"testserver"),
            (b"origin", b"https://app.example"),
        ],
    )
    assert [event["type"] for event in await run(host, connect())] == [
        "websocket.close"
    ]


async def test_asgi_websocket_connections_obey_the_configured_limit() -> None:
    app = Hinoki(runtime=RuntimeConfig(max_websockets=1))
    app.include(echo)
    async with ASGIClient(app) as client:
        adapter = client.adapter
        first = Peer("/echo/first", [])
        first.inbox.put_nowait(connect())
        first_task = asyncio.create_task(
            adapter(first.scope, first.receive, first.send)
        )
        for _ in range(100):
            if first.sent:
                break
            await asyncio.sleep(0)
        assert first.sent[0]["type"] == "websocket.accept"

        second = Peer("/echo/second", [])
        second.inbox.put_nowait(connect())
        await adapter(second.scope, second.receive, second.send)
        assert [event["type"] for event in second.sent] == ["websocket.close"]

        first.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await first_task


async def test_asgi_websocket_admission_obeys_query_and_header_byte_limits() -> None:
    for runtime, query in (
        (RuntimeConfig(max_query_bytes=1), b"a=1"),
        (RuntimeConfig(max_header_bytes=1), b""),
    ):
        app = Hinoki(runtime=runtime)
        app.include(echo)
        peer = Peer("/echo/limit", [])
        peer.scope["query_string"] = query
        peer.inbox.put_nowait(connect())
        async with ASGIClient(app) as client:
            await client.adapter(peer.scope, peer.receive, peer.send)
        assert [event["type"] for event in peer.sent] == ["websocket.close"]


async def test_a_host_the_application_does_not_allow_is_refused() -> None:
    sent = await run(
        Peer("/echo/a", []),
        connect(),
        settings=AppSettings(allowed_hosts=("api.example.com",)),
    )
    assert [event["type"] for event in sent] == ["websocket.close"]


async def test_a_message_over_the_limit_closes_with_1009() -> None:
    sent = await run(Peer("/echo/a", []), connect(), text("x" * 9))
    assert sent[-1]["type"] == "websocket.close"
    assert sent[-1]["code"] == 1009


async def test_a_failing_handler_closes_with_1011() -> None:
    sent = await run(Peer("/boom", []), connect())
    assert sent[-1]["code"] == 1011


async def test_an_unauthenticated_client_is_refused_before_accept() -> None:
    sent = await run(Peer("/private", []), connect())
    assert [event["type"] for event in sent] == ["websocket.close"]
    assert sent[0]["code"] == 1008


async def test_a_client_that_leaves_before_connecting_gets_nothing() -> None:
    sent = await run(Peer("/echo/a", []), {"type": "websocket.disconnect"})
    assert sent == []


async def test_a_refusal_is_sent_only_after_the_connect_event_is_read() -> None:
    order: list[str] = []
    peer = Peer("/nowhere", [])
    peer.inbox.put_nowait(connect())

    async def receive() -> dict[str, Any]:
        order.append("receive")
        return await peer.inbox.get()

    async def send(event: dict[str, Any]) -> None:
        order.append(event["type"])

    await asyncio.wait_for(ASGIAdapter(Hinoki())(peer.scope, receive, send), 5)
    assert order == ["receive", "websocket.close"]


async def test_a_client_gone_before_connecting_to_an_unknown_path_gets_nothing() -> (
    None
):
    assert await run(Peer("/nowhere", []), {"type": "websocket.disconnect"}) == []


class Rooms(API, path="/rooms"):
    greeting = "hello"

    @http.websocket("/{room}")
    async def join(self, room: str, socket: http.WebSocket, size: Later) -> None:
        await socket.send_text(f"{self.greeting} {room} {size + 1}")


Later = int  # defined after the handler that names it: read at include time


async def test_an_api_class_declares_websockets_under_its_prefix() -> None:
    peer = Peer("/rooms/lobby", [])
    peer.scope["query_string"] = b"size=3"
    app = Hinoki(include=[Rooms])
    for event in (connect(), {"type": "websocket.disconnect", "code": 1000}):
        peer.inbox.put_nowait(event)
    async with ASGIClient(app) as client:
        await asyncio.wait_for(client.adapter(peer.scope, peer.receive, peer.send), 5)
    assert peer.sent[0]["type"] == "websocket.accept"
    assert peer.sent[1] == {"type": "websocket.send", "text": "hello lobby 4"}


async def test_asgi_close_rejects_reserved_codes_and_limits_utf8_reason() -> None:
    peer = Peer("/echo/a", [])
    transport = ASGITransport(peer.receive, peer.send, 100)
    with pytest.raises(ValueError, match="cannot be sent"):
        await transport.close(1006)
    assert await transport.close(4001, "é" * 70)
    assert peer.sent == [{"type": "websocket.close", "code": 4001, "reason": "é" * 61}]
