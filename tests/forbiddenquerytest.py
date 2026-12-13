"""``forbidden_query=("key", ...)``: the named query keys are refused with an
``extra_forbidden`` problem while every other unknown key is still ignored."""

import pytest

from hinoki import Hinoki, http
from hinoki.errors import APIError, InputErrors
from hinoki.routing import RouteGroup
from tests.inputerrorstest import LANES, call


class BadParams(APIError):
    status = 422
    code = "033_001"
    message = "Invalid parameters."


group = RouteGroup("/g", forbidden_query=("page",))


@group.get("/items", forbidden_query=("sort",))
async def items(limit: int = 10) -> dict[str, int]:
    return {"limit": limit}


@http.get(
    "/mapped", forbidden_query=("page",), input_errors=InputErrors(query=BadParams)
)
async def mapped() -> dict[str, bool]:
    return {"ok": True}


def make_app() -> Hinoki:
    return Hinoki(include=[group, mapped])


@pytest.mark.parametrize("lane", LANES)
async def test_unknown_keys_are_still_ignored(lane: str) -> None:
    status, body, _ = await call(make_app(), lane, "GET", "/g/items?other=1&limit=3")
    assert (status, body) == (200, {"limit": 3})


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("key", ["sort", "page"])
async def test_a_forbidden_key_is_refused(lane: str, key: str) -> None:
    status, body, _ = await call(make_app(), lane, "GET", f"/g/items?{key}=1")
    assert (status, body["error"]) == (422, "validation_error")
    assert body["details"] == [
        {
            "path": key,
            "code": "extra_forbidden",
            "message": "Extra inputs are not permitted",
        }
    ]


@pytest.mark.parametrize("lane", LANES)
async def test_it_joins_the_other_query_problems(lane: str) -> None:
    _, body, _ = await call(make_app(), lane, "GET", "/g/items?limit=x&page=2")
    assert {d["code"] for d in body["details"]} == {"type", "extra_forbidden"}


@pytest.mark.parametrize("lane", LANES)
async def test_a_query_input_errors_class_answers_it(lane: str) -> None:
    status, body, _ = await call(make_app(), lane, "GET", "/mapped?page=1")
    assert (status, body["error"]) == (422, "033_001")
    assert body["details"][0]["code"] == "extra_forbidden"


def test_a_forbidden_key_must_be_a_name() -> None:
    with pytest.raises(ValueError, match="non-empty strings"):

        @http.get("/bad", forbidden_query=("",))
        async def bad() -> None:
            pass
