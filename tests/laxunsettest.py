"""``Coerce.LAX`` ends when nothing is left to convert: an empty payload, a
``__post_init__`` or an own ``__init__`` used to recurse until the stack ran out."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from hinoki import UNSET, Hinoki, Schema, Unset, http
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Coerce, SchemaConfig, SchemaExtra
from hinoki.testing import ASGIClient

LAX = SchemaConfig(coerce=Coerce.LAX)


class Partial(Schema, config=LAX):
    count: int | Unset = UNSET
    name: str | Unset = UNSET


class Lenient(Schema, config=SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)):
    count: int | Unset = UNSET


class Wrapper(Schema, config=LAX):
    inner: Partial


class Hooked(Schema, config=LAX):
    count: int = 0

    def __post_init__(self) -> None:
        pass


class HookedPartial(Schema, config=LAX):
    count: int | Unset = UNSET

    def __post_init__(self) -> None:
        pass


class OwnInit(Schema, config=LAX):
    count: int = 0

    def __init__(self, count: int = 0) -> None:
        object.__setattr__(self, "count", count)


def test_an_empty_payload_leaves_every_field_unset() -> None:
    assert Partial.validate({}) == Partial()
    assert Partial().count is UNSET
    assert Partial.validate({}).to_dict() == {}


def test_a_payload_of_ignored_keys_only_is_empty() -> None:
    assert Lenient.validate({"other": "1"}) == Lenient()


def test_an_empty_nested_payload_is_accepted() -> None:
    assert Wrapper.validate({"inner": {}}) == Wrapper(inner=Partial())


@pytest.mark.parametrize("cls", [Hooked, HookedPartial, OwnInit])
@pytest.mark.parametrize("data", [{}, {"count": 3}, {"count": "3"}])
def test_a_class_with_its_own_construction_converts_and_returns(
    cls: type[Any], data: dict[str, object]
) -> None:
    expected = cls(count=3) if data else cls()
    assert cls.validate(data) == expected
    assert cls(**data) == expected


@http.patch("/partial")
async def patch_partial(data: Partial) -> dict[str, Any]:
    return data.to_dict()


async def test_an_empty_request_body_reaches_the_handler_on_asgi() -> None:
    async with ASGIClient(Hinoki(include=[patch_partial])) as client:
        reply = await client.patch("/partial", json={})
    assert (reply.status, reply.body) == (200, {})


async def test_an_empty_request_body_reaches_the_handler_on_kiso() -> None:
    worker = KisoWorker(Hinoki(include=[patch_partial]), "127.0.0.1", 0)
    port = await worker.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"PATCH /partial HTTP/1.1\r\nhost: t\r\ncontent-type: application/json"
            b"\r\nconnection: close\r\ncontent-length: 2\r\n\r\n{}"
        )
        reply = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    finally:
        await worker.stop()
    assert reply.startswith(b"HTTP/1.1 200")
    assert reply.endswith(b"\r\n\r\n{}")
