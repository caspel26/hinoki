"""A formatter learns which route refused a ``ClaimsJWTAuth`` caller, on Kiso too."""

import json
from collections.abc import Callable

import pytest

from hinoki import Access, Hinoki, Mount, core, errors, http
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.errors import ErrorEvent, ErrorFormatter
from hinoki.http import Response
from hinoki.modules import ModuleContext
from hinoki.runtime.kiso import KisoWorker
from tests.kisoservertest import Received, fetch


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey("k", "HS256", b"k" * 32),)
    issuer = "tests"
    audience = "tests"


@http.get("/items/{item_id}", access=Access(Tokens(), permissions=["items:read"]))
async def item(item_id: int) -> dict[str, int]:
    return {"id": item_id}


def seen(event: ErrorEvent) -> Response:
    body = json.dumps([event.status, event.method, event.path, event.route])
    return Response(
        event.status, body, headers=event.headers, content_type="application/json"
    )


def token(*scopes: str) -> str:
    return Tokens().issue({"sub": "ada", "scopes": list(scopes)}, ttl=60)


async def answers(app: Hinoki, path: str) -> list[Received]:
    """An anonymous caller, a bad token, a caller without the permission and
    one with it."""
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        return [
            await fetch(port, "GET", path, extra)
            for extra in (
                "",
                "authorization: Bearer nonsense\r\n",
                f"authorization: Bearer {token()}\r\n",
                f"authorization: Bearer {token('items:read')}\r\n",
            )
        ]
    finally:
        await worker.stop()


def refused(status: int, path: str, route: str) -> list[object]:
    return [status, "GET", path, route]


def bodies(found: list[Received]) -> list[object]:
    return [json.loads(one.body) for one in found]


async def test_each_refusal_names_the_method_path_and_route() -> None:
    found = await answers(Hinoki(include=[item], error_formatter=seen), "/items/7")

    at = ("/items/7", "/items/{item_id}")
    assert bodies(found) == [
        refused(401, *at),
        refused(401, *at),
        refused(403, *at),
        {"id": 7},
    ]
    assert found[0].header("www-authenticate").startswith("Bearer")


async def test_a_mount_formatter_answers_its_refusals() -> None:
    app = Hinoki(include=[Mount("/v2", [item], error_formatter=seen)])

    found = await answers(app, "/v2/items/7")

    assert bodies(found)[2] == refused(403, "/v2/items/7", "/v2/items/{item_id}")


async def test_a_formatter_set_at_startup_sees_the_route() -> None:
    async def startup(_ctx: ModuleContext) -> None:
        app.errors.set_formatter(seen)

    app = Hinoki(include=[item], on_startup=[startup])

    found = await answers(app, "/items/7")

    assert bodies(found)[2] == refused(403, "/items/7", "/items/{item_id}")


@pytest.mark.parametrize(
    ("wrap", "covered"),
    [
        (lambda f: errors.scoped(f, (401,)), {401}),
        (lambda f: errors.scoped(f, (403,)), {403}),
        (lambda f: errors.scoped(f, (404,)), set[int]()),
    ],
)
async def test_a_scoped_formatter_takes_only_its_refusals(
    wrap: Callable[[ErrorFormatter], ErrorFormatter], covered: set[int]
) -> None:
    app = Hinoki(include=[item], error_formatter=wrap(seen))

    found = await answers(app, "/items/7")

    for one in found[:3]:
        body = core.decode_json(one.body)
        if one.status in covered:
            assert body == refused(one.status, "/items/7", "/items/{item_id}")
        else:
            assert body["error"] in {"unauthorized", "forbidden"}
    assert [one.status for one in found] == [401, 401, 403, 200]
