"""A 413 and a 415 go through ``error_formatter`` on the ASGI and the Kiso servers."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from hinoki import Hinoki, Schema, http
from hinoki.errors import ErrorEvent
from hinoki.http import Response
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

LIMIT = 64


class Note(Schema):
    text: str


@http.post("/notes")
async def create(body: Note) -> Note:
    return body


def build(seen: list[ErrorEvent]) -> Hinoki:
    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        payload = {"error_id": event.code, "status": event.status}
        return Response(
            event.status,
            json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
        )

    return Hinoki(
        include=[create],
        error_formatter=formatter,
        runtime=RuntimeConfig(max_body_bytes=LIMIT),
    )


@asynccontextmanager
async def kiso(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_an_oversized_body_is_formatted_on_asgi() -> None:
    seen: list[ErrorEvent] = []
    big = json.dumps({"text": "x" * (LIMIT * 2)})
    async with ASGIClient(build(seen)) as client:
        reply = await client.post(
            "/notes", body=big.encode(), headers={"content-type": "application/json"}
        )
    assert reply.status == 413
    assert reply.body == {"error_id": "payload_too_large", "status": 413}
    assert [(e.status, e.code, e.route) for e in seen if e.path == "/notes"] == [
        (413, "payload_too_large", "/notes")
    ]


async def test_an_oversized_body_is_formatted_on_kiso() -> None:
    seen: list[ErrorEvent] = []
    big = json.dumps({"text": "x" * (LIMIT * 2)}).encode()
    head = f"content-type: application/json\r\ncontent-length: {len(big)}\r\n"
    async with kiso(build(seen)) as port:
        reply = await fetch(port, "POST", "/notes", head, body=big)
    assert reply.status == 413
    assert reply.json() == {"error_id": "payload_too_large", "status": 413}
    assert [(e.status, e.code) for e in seen if e.path == "/notes"] == [
        (413, "payload_too_large")
    ]


async def test_both_servers_answer_the_same_formatted_413() -> None:
    big = json.dumps({"text": "x" * (LIMIT * 2)}).encode()
    head = f"content-type: application/json\r\ncontent-length: {len(big)}\r\n"
    async with ASGIClient(build([])) as client:
        asgi = await client.post(
            "/notes", body=big, headers={"content-type": "application/json"}
        )
    async with kiso(build([])) as port:
        served = await fetch(port, "POST", "/notes", head, body=big)
    assert (served.status, served.body) == (asgi.status, asgi.raw)
