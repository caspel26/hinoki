"""The 422 problems of a plain path or query parameter are the same on both lanes.

The Kiso server judges a plain parameter in Rust; the ASGI client judges it in
Python. An ``error_formatter`` must see identical ``ErrorEvent.problems`` from
either, and the default (no formatter) body must not change.
"""

# ruff: noqa: E501 - the golden bodies are one literal per line
from __future__ import annotations

import json
import re
from dataclasses import asdict
from typing import Annotated, Literal
from uuid import UUID

import pytest

from hinoki import Hinoki, Schema, http
from hinoki.errors import ErrorEvent
from hinoki.fields import Field
from hinoki.http import Response
from hinoki.settings import AppSettings
from hinoki.testing import ASGIClient
from tests.errorformattertest import kiso_server
from tests.kisoservertest import fetch


class Filters(Schema):
    limit: Annotated[int, Field(ge=1, le=10)] = 1
    name: Annotated[str, Field(max_length=3)] = ""
    color: Literal["red", "green"] = "red"


@http.get("/q")
async def plain(n: int, b: bool = False) -> dict[str, object]:
    return {"n": n, "b": b}


@http.get("/f")
async def floats(x: float, u: UUID) -> dict[str, object]:
    return {"x": x, "u": str(u)}


@http.get("/p/{item_id}")
async def by_path(item_id: int, tag: str = "") -> dict[str, object]:
    return {"item_id": item_id, "tag": tag}


@http.get("/filters")
async def filtered(query: http.Query[Filters]) -> dict[str, object]:
    return {"limit": query.limit}


class Payload(Schema):
    count: int


@http.get("/g/{k}")
async def grouped(k: int, query: http.Query[Filters]) -> dict[str, object]:
    return {"k": k, "limit": query.limit}


@http.post("/b/{k}")
async def posted(k: int, data: Payload, tag: str = "") -> dict[str, object]:
    return {"k": k, "count": data.count}


class Settings(AppSettings):
    allowed_hosts: tuple[str, ...] = ("localhost", "testserver")


def formatter(event: ErrorEvent) -> Response | None:
    if event.status != 422:
        return None
    return Response(
        422,
        json.dumps([asdict(problem) for problem in event.problems]),
        content_type="application/json",
    )


def make(*, formatted: bool = True) -> Hinoki:
    return Hinoki(
        settings=Settings,
        include=[plain, floats, by_path, filtered, grouped, posted],
        error_formatter=formatter if formatted else None,
    )


JSON = {"content-type": "application/json"}


def method_of(target: str) -> tuple[str, bytes]:
    """A target under ``/b/`` is a POST with a body that is itself invalid."""
    return ("POST", b'{"count": "x"}') if target.startswith("/b/") else ("GET", b"")


async def on_asgi(app: Hinoki, target: str) -> tuple[int, bytes]:
    path, _, query = target.partition("?")
    method, body = method_of(target)
    async with ASGIClient(app, host="localhost") as client:
        reply = await client.request(
            method, path, query=query, body=body, headers=JSON if body else None
        )
    return reply.status, reply.raw


async def on_kiso(app: Hinoki, target: str) -> tuple[int, bytes]:
    method, body = method_of(target)
    extra = f"content-type: application/json\r\ncontent-length: {len(body)}\r\n"
    async with kiso_server(app) as port:
        reply = await fetch(
            port, method, target, extra if body else "", host="localhost", body=body
        )
    return reply.status, reply.body


CASES = [
    "/q?n=abc&b=maybe",
    "/q",
    "/q?n=1&n=2",
    "/q?n=1.5",
    "/q?n=",
    "/f?x=abc&u=nope",
    "/f?x=1e&u=00000000-0000-0000-0000-00000000000g",
    "/f?u=00000000-0000-0000-0000-000000000001",
    "/p/abc",
    "/p/x?tag=a&tag=b",
    "/filters?limit=0&name=toolong&color=blue",
    "/filters?limit=11",
    "/filters?limit=abc",
    "/g/abc?limit=0",
    "/g/1?limit=0&limit=2",
    "/b/abc",
    "/b/1?tag=a&tag=b",
]


@pytest.mark.parametrize("target", CASES)
async def test_the_problems_of_both_lanes_are_identical(target: str) -> None:
    asgi = await on_asgi(make(), target)
    kiso = await on_kiso(make(), target)
    assert asgi[0] == 422
    assert kiso == asgi
    problems = json.loads(asgi[1])
    assert problems
    assert all(problem["loc"] for problem in problems)


async def test_a_plain_parameter_problem_is_structured() -> None:
    _, body = await on_kiso(make(), "/q?n=abc&b=maybe")
    assert json.loads(body) == [
        {
            "path": "n",
            "code": "type",
            "message": "invalid value",
            "expected": "int",
            "got": "string",
            "ctx": None,
            "loc": ["query", "n"],
        },
        {
            "path": "b",
            "code": "type",
            "message": "invalid value",
            "expected": "bool",
            "got": "string",
            "ctx": None,
            "loc": ["query", "b"],
        },
    ]


async def test_no_submitted_value_enters_a_problem() -> None:
    secret = "s3cr3t-value"  # noqa: S105 - a marker, not a credential
    for target in (f"/q?n={secret}", f"/p/{secret}", f"/f?x={secret}&u={secret}"):
        _, body = await on_kiso(make(), target)
        assert secret.encode() not in body


# The bytes of the default 422 (no formatter, request id masked), recorded from
# the tree before the native input error carried structured fields.
DEFAULT: dict[str, bytes] = {
    "/q?n=abc&b=maybe": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"n","code":"type","message":"invalid value"},'
        b'{"path":"b","code":"type","message":"invalid value"}]}'
    ),
    "/q": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"n","code":"required","message":"query parameter is required"}]}'
    ),
    "/q?n=1&n=2": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"n","code":"duplicate","message":"given more than once"}]}'
    ),
    "/q?n=1.5": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"n","code":"type","message":"invalid value"}]}'
    ),
    "/q?n=": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"n","code":"type","message":"invalid value"}]}'
    ),
    "/f?x=abc&u=nope": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"x","code":"type","message":"invalid value"},'
        b'{"path":"u","code":"type","message":"invalid value"}]}'
    ),
    "/f?x=1e&u=00000000-0000-0000-0000-00000000000g": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"x","code":"type","message":"invalid value"},'
        b'{"path":"u","code":"type","message":"invalid value"}]}'
    ),
    "/f?u=00000000-0000-0000-0000-000000000001": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"x","code":"required","message":"query parameter is required"}]}'
    ),
    "/p/abc": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"item_id","code":"type","message":"invalid value"}]}'
    ),
    "/p/x?tag=a&tag=b": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"item_id","code":"type","message":"invalid value"},'
        b'{"path":"tag","code":"duplicate","message":"given more than once"}]}'
    ),
    "/filters?limit=0&name=toolong&color=blue": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"query.limit","code":"ge","message":"must be greater than or equal to 1"},'
        b'{"path":"query.name","code":"max_length","message":"at most 3 characters"},'
        b'{"path":"query.color","code":"one_of","message":"must be one of \'red\', \'green\'"}]}'
    ),
    "/filters?limit=11": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"query.limit","code":"le","message":"must be less than or equal to 10"}]}'
    ),
    "/filters?limit=abc": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"query.limit","code":"type","message":"expected an integer"}]}'
    ),
    "/g/abc?limit=0": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"k","code":"type","message":"invalid value"},'
        b'{"path":"query.limit","code":"ge","message":"must be greater than or equal to 1"}]}'
    ),
    "/g/1?limit=0&limit=2": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"query.limit","code":"type","message":"expected an integer"}]}'
    ),
    "/b/abc": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"k","code":"type","message":"invalid value"},'
        b'{"path":"data.count","code":"type","message":"expected an integer"}]}'
    ),
    "/b/1?tag=a&tag=b": (
        b'{"error":"validation_error","request_id":"-","details":[{"path":"data.count","code":"type","message":"expected an integer"},'
        b'{"path":"tag","code":"duplicate","message":"given more than once"}]}'
    ),
}


def masked(body: bytes) -> bytes:
    return re.sub(rb'"request_id":"[0-9a-f]+"', b'"request_id":"-"', body)


@pytest.mark.parametrize("target", CASES)
async def test_the_default_422_bytes_are_unchanged(target: str) -> None:
    for served in (on_asgi, on_kiso):
        status, body = await served(make(formatted=False), target)
        assert (status, masked(body)) == (422, DEFAULT[target])
