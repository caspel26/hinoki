"""In-process tests of the ASGI adapter (no sockets)."""

import asyncio
import json
import threading
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest

from hinoki import API, Hinoki, context, http
from hinoki.errors import RegistrationError
from hinoki.http.request import Request
from hinoki.runtime import RuntimeConfig
from tests.harness import Client, Pool

release = threading.Event()


@http.get("/ping")
def ping(request: Request) -> dict[str, str]:
    return {"pong": "yes"}


@http.get("/items/{item_id}")
async def item(request: Request, item_id: int) -> dict[str, int]:
    return {"id": item_id}


@http.get("/rid")
def request_id_in_thread(request: Request) -> dict[str, str | None]:
    return {"rid": context.request_id.get()}


@http.get("/boom")
async def boom(request: Request) -> None:
    raise RuntimeError("secret internal detail")


@http.get("/slow-async")
async def slow_async(request: Request) -> None:
    await asyncio.sleep(5)


@http.get("/block")
def block(request: Request) -> None:
    release.wait(5)


@http.post("/made", status=201)
async def made(request: Request) -> dict[str, bool]:
    return {"ok": True}


@http.get("/nothing")
async def nothing(request: Request) -> None:
    return None


@http.get("/echo/{name}")
async def echo(request: Request, name: str) -> dict[str, str]:
    return {"name": name}


@http.get("/gone", status=204)
async def gone(request: Request) -> dict[str, str]:
    return {"ignored": "body"}


@http.get("/ratio/{value}")
async def ratio(request: Request, value: float) -> dict[str, float]:
    return {"value": value}


class Things(API, path="/things"):
    @http.get("/{thing_id}")
    def one(self, request: Request, thing_id: UUID) -> dict[str, str]:
        return {"id": str(thing_id)}


@http.get("/p/{p}")
def wrong_name(request: Request, q: str) -> None: ...


@http.get("/t/{t}")
def bad_type(request: Request, t: list[int]) -> None: ...


def make_app(**config: float) -> Hinoki:
    app = Hinoki(runtime=RuntimeConfig(**config))  # type: ignore[arg-type]
    app.include(
        ping,
        item,
        request_id_in_thread,
        boom,
        slow_async,
        block,
        made,
        nothing,
        echo,
        gone,
        ratio,
        Things,
    )
    return app


@pytest.fixture(autouse=True)
def reset_release() -> Iterator[None]:
    release.clear()
    yield
    release.set()


async def serve(pool: Pool, **config: float) -> Client:
    return await pool.start(make_app(**config))


async def test_dispatch_status_codes_and_bodies(pool: Pool) -> None:
    client = await serve(pool)
    ok = await client.request("GET", "/ping")
    assert (ok.status, ok.body) == (200, {"pong": "yes"})
    assert (await client.request("GET", "/items/42")).body == {"id": 42}
    assert (await client.request("POST", "/made")).status == 201
    empty = await client.request("GET", "/nothing")
    assert (empty.status, empty.body) == (204, None)
    assert (await client.request("GET", "/nope")).status == 404
    wrong = await client.request("DELETE", "/ping")
    assert (wrong.status, wrong.headers["allow"]) == (405, "GET, HEAD")
    bad = await client.request("GET", "/items/abc")
    assert bad.status == 422
    assert bad.body["details"][0]["path"] == "item_id"
    thing = UUID(int=5)
    assert (await client.request("GET", f"/things/{thing}")).body == {"id": str(thing)}
    assert (await client.request("GET", "/things/not-a-uuid")).status == 422


async def test_head_uses_get_status_headers_and_representation_length(
    pool: Pool,
) -> None:
    client = await serve(pool)
    get = await client.request("GET", "/ping")
    head = await client.request("HEAD", "/ping")
    assert head.status == get.status
    assert head.body is None
    assert head.headers["content-length"] == get.headers["content-length"]
    assert {
        key: value for key, value in head.headers.items() if key != "x-request-id"
    } == {key: value for key, value in get.headers.items() if key != "x-request-id"}
    assert head.headers["x-request-id"] != get.headers["x-request-id"]

    # Only the exact method name is HEAD; another spelling is not served as GET.
    lower = await client.request("head", "/ping")
    assert (lower.status, lower.headers["allow"]) == (405, "GET, HEAD")
    assert "pong" not in str(lower.body)

    gone = await client.request("HEAD", "/gone")
    assert gone.status == 204 and gone.body is None
    assert "content-length" not in gone.headers

    no_get = await client.request("HEAD", "/made")
    assert (no_get.status, no_get.headers["allow"]) == (405, "POST")


async def test_internal_errors_do_not_leak_and_carry_request_id(pool: Pool) -> None:
    client = await serve(pool)
    reply = await client.request("GET", "/boom")
    assert reply.status == 500
    assert reply.body["request_id"] == reply.headers["x-request-id"]
    assert "secret" not in json.dumps(reply.body)


async def test_generated_request_ids_are_32_hex_and_unique(pool: Pool) -> None:
    client = await serve(pool)
    ids = [
        (await client.request("GET", "/ping")).headers["x-request-id"]
        for _ in range(50)
    ]
    assert len(set(ids)) == 50
    assert all(len(rid) == 32 and int(rid, 16) >= 0 for rid in ids)
    assert len({rid[:16] for rid in ids}) == 1  # one prefix per worker


async def test_request_id_reaches_sync_handler_thread(pool: Pool) -> None:
    client = await serve(pool)
    reply = await client.request("GET", "/rid")
    assert reply.body["rid"] == reply.headers["x-request-id"]
    assert context.request_id.get() is None  # reset after the request


async def test_request_timeout_maps_to_504(pool: Pool) -> None:
    client = await serve(pool, request_timeout=0.1)
    assert (await client.request("GET", "/slow-async")).status == 504


async def test_saturated_executor_sheds_sync_routes_but_async_routes_keep_working(
    pool: Pool,
) -> None:
    client = await serve(pool, sync_workers=1, sync_queue=0, request_timeout=5)
    first = asyncio.create_task(client.request("GET", "/block"))
    await asyncio.sleep(0.1)
    shed = await client.request("GET", "/rid")
    assert (shed.status, shed.body["error"]) == (503, "overloaded")
    assert shed.headers["retry-after"] == "1"
    assert (await client.request("GET", "/items/1")).status == 200  # async route
    release.set()
    assert (await first).status == 204


async def test_not_ready_before_startup_and_after_shutdown(pool: Pool) -> None:
    before = Client(make_app().asgi())
    assert (await before.request("GET", "/ping")).status == 503
    client = await serve(pool)
    assert await client.lifespan_event("shutdown") == "lifespan.shutdown.complete"
    assert (await client.request("GET", "/ping")).status == 503


@pytest.mark.parametrize("handler", [wrong_name, bad_type])
def test_unsupported_signatures_fail_when_included(handler: Any) -> None:
    with pytest.raises(RegistrationError):
        Hinoki().include(handler)


async def test_204_has_no_body_and_no_content_length(pool: Pool) -> None:
    client = await serve(pool)
    reply = await client.request("GET", "/gone")
    assert (reply.status, reply.body) == (204, None)
    assert "content-length" not in reply.headers


async def test_routing_uses_the_raw_path_and_decodes_parameters(pool: Pool) -> None:
    client = await serve(pool)
    slash = await client.request("GET", "/echo/a/b", raw_path=b"/echo/a%2Fb")
    assert (slash.status, slash.body) == (200, {"name": "a/b"})
    unicode = await client.request("GET", "/echo/x", raw_path=b"/echo/%E4%BD%A0")
    assert unicode.body == {"name": "\u4f60"}
    bad = await client.request("GET", "/echo/x", raw_path=b"/echo/%FF")
    assert bad.status == 400
    assert (await client.request("GET", "/echo/a%2Fb")).status == 200  # no raw_path


@pytest.mark.parametrize("value", [" 42", "nan", "inf", "1_0", "\u0664\u0662"])
async def test_numeric_parameters_are_strict(pool: Pool, value: str) -> None:
    client = await serve(pool)
    assert (await client.request("GET", f"/ratio/{value}")).status == 422
    assert (await client.request("GET", "/ratio/2.5")).body == {"value": 2.5}
