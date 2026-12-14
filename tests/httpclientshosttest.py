"""``RequestOptions.host`` and ``ClientResponse.header_items``."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar

import pytest

from hinoki.http.clients import FakeReply, HTTPClient


class _Echo(BaseHTTPRequestHandler):
    seen: ClassVar[list[str | None]] = []

    def do_GET(self) -> None:
        self.seen.append(self.headers.get("host"))
        self.send_response(200)
        self.send_header("set-cookie", "a=1; Path=/")
        self.send_header("set-cookie", "b=2; Path=/")
        self.send_header("vary", "accept")
        self.send_header("content-length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def echo_url() -> Iterator[str]:
    _Echo.seen.clear()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    thread.join()


async def test_host_override_is_the_host_header(echo_url: str) -> None:
    async with HTTPClient(allow_private_addresses=True) as client:
        await client.arequest("GET", f"{echo_url}/x", host="tenant.example.test")
        await client.arequest("GET", f"{echo_url}/x")
    assert _Echo.seen[0] == "tenant.example.test"
    assert _Echo.seen[1] == echo_url.removeprefix("http://")


@pytest.mark.parametrize(
    "host",
    [
        "a\r\nX-Injected: 1",
        "a\nb",
        "a\x00b",
        "a b",
        "user@host",
        "host:99999",
        "[zz]",
        "[a_b]",
    ],
)
async def test_invalid_host_is_refused_without_connecting(
    echo_url: str, host: str
) -> None:
    async with HTTPClient(allow_private_addresses=True) as client:
        with pytest.raises(ValueError, match="Host"):
            await client.arequest("GET", f"{echo_url}/x", host=host)
    assert _Echo.seen == []


async def test_header_items_keep_repeated_headers_in_order(echo_url: str) -> None:
    async with HTTPClient(allow_private_addresses=True) as client:
        response = await client.arequest("GET", f"{echo_url}/x")
    cookies = [v for k, v in response.header_items if k == "set-cookie"]
    assert cookies == ["a=1; Path=/", "b=2; Path=/"]
    assert response.headers["set-cookie"] == "b=2; Path=/"
    assert ("vary", "accept") in response.header_items


async def test_fake_transport_sends_host_and_keeps_repeated_headers() -> None:
    fake = HTTPClient.fake(
        {
            ("GET", "/x"): FakeReply(
                headers={"a": "1"},
                header_items=(("set-cookie", "a=1"), ("set-cookie", "b=2")),
            )
        }
    )
    response = await fake.arequest("GET", "/x", host="tenant.example.test")
    assert fake.calls[0].headers["host"] == "tenant.example.test"
    assert [v for k, v in response.header_items if k == "set-cookie"] == [
        "a=1",
        "b=2",
    ]
    assert ("a", "1") in response.header_items
    with pytest.raises(ValueError, match="Host"):
        await fake.arequest("GET", "/x", host="a\r\nb")
