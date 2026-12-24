"""``constant=True``: a JSON answer that Kiso builds once and serves without
running Python, byte-identical to the ordinary answer of the same handler."""

from __future__ import annotations

from collections import Counter

import pytest

from hinoki import Access, Hinoki, http
from hinoki.http.middleware import Middleware
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.listener import open_listener
from hinoki.settings import AppSettings, CorsSettings, MetricsSettings
from tests.kisometricstest import fetch as scrape
from tests.kisoservertest import comparable, fetch
from tests.providers import TokenAuth

CALLS: Counter[str] = Counter()
PAYLOAD = [{"id": n, "name": f"item-{n}"} for n in range(5)]


@pytest.fixture(autouse=True)
def fresh_calls() -> None:
    CALLS.clear()


@http.get("/frozen", constant=True)
async def frozen() -> list[dict[str, object]]:
    CALLS["frozen"] += 1
    return PAYLOAD


@http.get("/live")
async def live() -> list[dict[str, object]]:
    CALLS["live"] += 1
    return PAYLOAD


@http.get("/guarded", constant=True, access=Access(auth=TokenAuth()))
async def guarded() -> dict[str, str]:
    return {"secret": "value"}


async def test_a_constant_answer_matches_the_ordinary_one() -> None:
    worker = KisoWorker(Hinoki(include=[frozen, live]), "127.0.0.1", 0)
    port = await worker.start()
    try:
        for _ in range(3):
            fixed = await fetch(port, "GET", "/frozen")
            ordinary = await fetch(port, "GET", "/live")
            assert fixed.status == ordinary.status == 200
            assert fixed.body == ordinary.body
            assert comparable(fixed.headers) == comparable(ordinary.headers)
            assert len(fixed.header("x-request-id")) == 32
        assert CALLS == {"frozen": 1, "live": 3}
    finally:
        await worker.stop()


async def test_a_constant_head_keeps_the_length_and_drops_the_body() -> None:
    worker = KisoWorker(Hinoki(include=[frozen, live]), "127.0.0.1", 0)
    port = await worker.start()
    try:
        get = await fetch(port, "GET", "/frozen")
        head = await fetch(port, "HEAD", "/frozen")
        assert head.status == 200 and head.body == b""
        assert head.header("content-length") == get.header("content-length")
        assert comparable(head.headers) == comparable(get.headers)
    finally:
        await worker.stop()


async def test_with_cors_configured_the_ordinary_path_answers() -> None:
    settings = AppSettings(cors=CorsSettings(origins=("https://client.example",)))
    worker = KisoWorker(Hinoki(include=[frozen], settings=settings), "127.0.0.1", 0)
    port = await worker.start()
    try:
        origin = "origin: https://client.example\r\n"
        answer = await fetch(port, "GET", "/frozen", origin)
        assert answer.header("access-control-allow-origin") == "https://client.example"
        plain = await fetch(port, "GET", "/frozen")
        assert plain.status == 200
        # The snapshot, then one handler run per request.
        assert CALLS["frozen"] == 3
    finally:
        await worker.stop()


async def test_a_constant_answer_is_counted_by_route_pattern() -> None:
    listener = open_listener("127.0.0.1", 0, 16)
    metrics_port = listener.getsockname()[1]
    options = MetricsSettings(listen=f"127.0.0.1:{metrics_port}").native_options(
        version="test", fd=listener.detach()
    )
    worker = KisoWorker(Hinoki(include=[frozen]), "127.0.0.1", 0, metrics=options)
    port = await worker.start()
    try:
        await fetch(port, "GET", "/frozen")
        await fetch(port, "GET", "/frozen")
        page = await scrape(metrics_port, "/metrics")
        assert 'route="/frozen",method="GET",status="2xx",worker="0"} 2' in page
        assert CALLS["frozen"] == 1
    finally:
        await worker.stop()


async def test_startup_fails_for_a_constant_route_the_lane_cannot_answer() -> None:
    worker = KisoWorker(Hinoki(include=[guarded]), "127.0.0.1", 0)
    with pytest.raises(RuntimeError, match="constant=True needs a plain"):
        await worker.start()


def test_constant_refuses_a_guarded_declaration() -> None:
    async def one() -> dict[str, str]:
        return {}

    async def two() -> dict[str, str]:
        return {}

    with pytest.raises(ValueError, match="constant=True cannot be combined"):
        http.get("/x", constant=True, middleware=[Middleware()])(one)
    with pytest.raises(ValueError, match="takes True or False"):
        http.get("/y", constant=1)(two)  # type: ignore[arg-type]


async def test_a_constant_handler_that_awaits_fails_startup() -> None:
    async def load() -> int:
        return 1

    @http.get("/awaiting", constant=True)
    async def awaiting() -> dict[str, int]:
        return {"value": await load()}

    worker = KisoWorker(Hinoki(include=[awaiting]), "127.0.0.1", 0)
    with pytest.raises(RuntimeError, match="cannot await"):
        await worker.start()
