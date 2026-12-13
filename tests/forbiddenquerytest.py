"""``forbidden_query=("key", ...)``: the named query keys are refused with an
``extra_forbidden`` problem while every other unknown key is still ignored."""

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import pytest

from hinoki import Hinoki, http
from hinoki.errors import APIError, InputErrors, RegistrationError
from hinoki.fields import Field
from hinoki.filters import Eq, FilterSet
from hinoki.http import Query
from hinoki.pagination import PageNumberPagination, PageParams
from hinoki.routing import RouteGroup
from hinoki.schema import Schema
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


class Lookup(Schema):
    term: str = ""
    size: Annotated[int, Field(alias="per")] = 10


class Listing(FilterSet):
    paid: Eq[bool]
    ordering = ("paid",)


def scalar() -> Callable[..., Awaitable[object]]:
    async def action(page: int = 1) -> dict[str, int]:
        return {"page": page}

    return action


def schema_query() -> Callable[..., Awaitable[object]]:
    async def action(lookup: Query[Lookup]) -> dict[str, int]:
        return {"size": lookup.size}

    return action


def paged() -> Callable[..., Awaitable[object]]:
    async def action(page: PageParams) -> dict[str, int]:
        return {"page": page.page}

    return action


def filtered() -> Callable[..., Awaitable[object]]:
    async def action(filters: Listing) -> dict[str, bool]:
        return {"ok": True}

    return action


@pytest.mark.parametrize(
    ("handler", "options", "name"),
    [
        (scalar, {}, "page"),
        (schema_query, {}, "term"),
        (schema_query, {}, "per"),
        (schema_query, {}, "size"),
        (paged, {"pagination": PageNumberPagination()}, "page_size"),
        (filtered, {}, "ordering"),
        (filtered, {}, "paid"),
    ],
)
def test_a_forbidden_key_cannot_be_one_the_action_reads(
    handler: Callable[[], Callable[..., Awaitable[object]]],
    options: dict[str, Any],
    name: str,
) -> None:
    route = http.get("/r", forbidden_query=(name,), **options)(handler())
    with pytest.raises(RegistrationError, match=f"reads: \\['{name}'\\]"):
        Hinoki(include=[route]).openapi()


def test_a_name_inherited_from_the_group_is_checked_too() -> None:
    inherited = RouteGroup("/i", forbidden_query=("page",))
    inherited.get("/")(scalar())
    with pytest.raises(RegistrationError, match="forbidden_query"):
        Hinoki(include=[inherited]).openapi()
