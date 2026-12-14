"""``Deferred[Body]``: the action judges the body itself, after its own lookup, and
a failure answers as an eager body problem does (``input_errors=`` included), on
both lanes. A plain body parameter keeps judging first."""

from collections.abc import Callable

import pytest

from hinoki import Hinoki, http
from hinoki.errors import APIError, InputErrors, NotFound, RegistrationError
from hinoki.http import Deferred
from hinoki.routing import RouteGroup
from hinoki.schema import Schema
from hinoki.testing import ASGIClient
from tests.inputerrorstest import LANES, call


class BadPayload(APIError):
    status = 400
    code = "022_001"
    message = "Invalid payload."


class Item(Schema):
    name: str


group = RouteGroup("/d", input_errors=InputErrors(body=BadPayload))
ROWS = {1}


@group.patch("/lazy/{n}")
async def lazy(n: int, item: Deferred[Item]) -> dict[str, str]:
    if n not in ROWS:
        raise NotFound()
    return {"name": item.value().name}


@group.patch("/eager/{n}")
async def eager(n: int, item: Item) -> dict[str, str]:
    if n not in ROWS:
        raise NotFound()
    return {"name": item.name}


@group.patch("/twice/{n}")
async def twice(n: int, item: Deferred[Item]) -> dict[str, bool]:
    return {"same": item.value() is item.value()}


@http.patch("/plain/{n}")
async def plain(n: int, item: Deferred[Item]) -> dict[str, str]:
    item.value()
    return {}


def make_app() -> Hinoki:
    return Hinoki(include=[group, plain])


@pytest.mark.parametrize("lane", LANES)
async def test_the_lookup_answers_before_an_invalid_body(lane: str) -> None:
    lazy_got, lazy_body, _ = await call(make_app(), lane, "PATCH", "/d/lazy/9", {})
    eager_got, eager_body, _ = await call(make_app(), lane, "PATCH", "/d/eager/9", {})
    assert (lazy_got, lazy_body["error"]) == (404, "not_found")
    assert (eager_got, eager_body["error"]) == (400, "022_001")


@pytest.mark.parametrize("lane", LANES)
async def test_an_invalid_body_answers_as_the_eager_one_does(lane: str) -> None:
    got, body, _ = await call(make_app(), lane, "PATCH", "/d/lazy/1", {"name": 3})
    want, expected, _ = await call(make_app(), lane, "PATCH", "/d/eager/1", {"name": 3})
    assert (got, body["error"], body["details"]) == (
        want,
        expected["error"],
        expected["details"],
    )
    assert body["details"][0]["path"] == "item.name"


@pytest.mark.parametrize("lane", LANES)
async def test_a_valid_body_is_read_once(lane: str) -> None:
    got, body, _ = await call(make_app(), lane, "PATCH", "/d/lazy/1", {"name": "a"})
    assert (got, body) == (200, {"name": "a"})
    got, body, _ = await call(make_app(), lane, "PATCH", "/d/twice/1", {"name": "a"})
    assert (got, body) == (200, {"same": True})


@pytest.mark.parametrize("lane", LANES)
async def test_without_input_errors_the_default_answer_stays(lane: str) -> None:
    got, body, _ = await call(make_app(), lane, "PATCH", "/plain/1", {"name": 3})
    assert (got, body["error"]) == (422, "validation_error")


async def test_a_malformed_body_waits_for_the_action_too() -> None:
    json_type = {"content-type": "application/json"}
    async with ASGIClient(make_app()) as client:
        missing = await client.patch("/d/lazy/9", body=b"{", headers=json_type)
        bad = await client.patch("/d/lazy/1", body=b"{", headers=json_type)
    assert missing.status == 404
    assert bad.status == 400


@http.get("/x")
async def read_it(item: Deferred[Item]) -> dict[str, str]:
    return {}


@http.post("/y")
async def post_it(item: Deferred[int]) -> dict[str, str]:
    return {}


@pytest.mark.parametrize("route", [read_it, post_it])
def test_deferred_needs_a_schema_body_of_a_body_method(
    route: Callable[..., object],
) -> None:
    with pytest.raises(RegistrationError, match="Deferred"):
        Hinoki(include=[route])


def test_the_openapi_document_shows_the_body_as_an_eager_one() -> None:
    paths = make_app().openapi()["paths"]
    lazy_body = paths["/d/lazy/{n}"]["patch"]["requestBody"]
    assert lazy_body == paths["/d/eager/{n}"]["patch"]["requestBody"]
