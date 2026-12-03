"""The ``fastapi``, ``django-rest-framework`` and ``litestar`` profiles.

The expected bodies are goldens: each was written by running FastAPI 0.165.0
(pydantic 2.14.4, Starlette 1.10.0), Django REST framework 3.18.3 on Django 6.1.4
or Litestar 2.25.0 (msgspec 0.23.0), debug off, against an endpoint of the same
shape, and copied here as a literal.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any

import pytest

from hinoki import Access, Hinoki, Schema, http
from hinoki.auth import BearerAuth, Caller
from hinoki.errors import ErrorContract, NotFound
from hinoki.fields import Field
from hinoki.porting import django_rest_framework as drf
from hinoki.porting import fastapi, litestar
from hinoki.profiles import Profile
from hinoki.testing import ASGIClient, Response

PROFILES = [fastapi.PROFILE, drf.PROFILE, litestar.PROFILE]


class Item(Schema):
    name: Annotated[str, Field(max_length=5)]
    qty: Annotated[int, Field(ge=1)]


class Basket(Schema):
    items: list[Item]
    tags: list[int]


class Rules(Schema):
    code: Annotated[str, Field(min_length=3)]
    limit: Annotated[int, Field(le=10)]
    ratio: float
    on: bool
    seen: datetime
    day: date
    tags: Annotated[list[int], Field(min_length=2)]
    label: str
    item: Item


class Tokens(BearerAuth[None]):
    def resolve_token(self, token: str) -> Caller[None] | None:
        return None


@http.get("/items/{item_id}")
async def read(item_id: int, q: int = 0) -> dict[str, object]:
    if item_id == 0:
        raise NotFound("no such item")
    if item_id == 8:
        raise NotFound
    if item_id == 9:
        raise RuntimeError("boom")
    return {"at": datetime(2026, 1, 2, 3, 4, 5, 123456, UTC), "name": "tè"}


@http.post("/items")
async def create(data: Item) -> Item:
    return data


@http.post("/baskets")
async def fill(data: Basket) -> int:
    return len(data.items)


@http.post("/rules")
async def check(data: Rules) -> int:
    return 1


@http.get("/secret", access=Access(Tokens()))
async def secret() -> int:
    return 1


def application(profile: Profile) -> Hinoki:
    return Hinoki(include=[read, create, fill, check, secret], profile=profile)


async def call(profile: Profile, method: str, path: str, **options: Any) -> Response:
    async with ASGIClient(application(profile)) as client:
        return await client.request(method, path, **options)


BAD = {"name": "toolongname", "qty": 0}
ITEM = {"name": "a", "qty": 1}


@pytest.mark.parametrize(
    ("profile", "method", "path", "options", "status", "body"),
    [
        (fastapi.PROFILE, "GET", "/items/0", {}, 404, b'{"detail":"no such item"}'),
        (fastapi.PROFILE, "GET", "/nope", {}, 404, b'{"detail":"Not Found"}'),
        (
            fastapi.PROFILE,
            "DELETE",
            "/items/1",
            {},
            405,
            b'{"detail":"Method Not Allowed"}',
        ),
        (fastapi.PROFILE, "GET", "/secret", {}, 401, b'{"detail":"Not authenticated"}'),
        (fastapi.PROFILE, "GET", "/items/9", {}, 500, b"Internal Server Error"),
        (
            fastapi.PROFILE,
            "GET",
            "/items/1",
            {"query": "q=x"},
            422,
            b'{"detail":[{"type":"int_parsing","loc":["query","q"],"msg":"Input '
            b'should be a valid integer, unable to parse string as an integer"}]}',
        ),
        (
            fastapi.PROFILE,
            "POST",
            "/items",
            {"json": BAD},
            422,
            b'{"detail":[{"type":"string_too_long","loc":["body","name"],"msg":'
            b'"String should have at most 5 characters","ctx":{"max_length":5}},'
            b'{"type":"greater_than_equal","loc":["body","qty"],"msg":"Input should '
            b'be greater than or equal to 1","ctx":{"ge":1}}]}',
        ),
        (
            drf.PROFILE,
            "GET",
            "/items/8",
            {},
            404,
            b'{"detail":"Not found."}',
        ),
        (drf.PROFILE, "GET", "/items/0", {}, 404, b'{"detail":"no such item"}'),
        (
            drf.PROFILE,
            "DELETE",
            "/items/1",
            {},
            405,
            b'{"detail":"Method \\"DELETE\\" not allowed."}',
        ),
        (
            drf.PROFILE,
            "GET",
            "/secret",
            {},
            401,
            b'{"detail":"Authentication credentials were not provided."}',
        ),
        (
            drf.PROFILE,
            "POST",
            "/items",
            {"json": BAD},
            400,
            b'{"name":["Ensure this field has no more than 5 characters."],'
            b'"qty":["Ensure this value is greater than or equal to 1."]}',
        ),
        (
            drf.PROFILE,
            "POST",
            "/items",
            {"json": {}},
            400,
            b'{"name":["This field is required."],"qty":["This field is required."]}',
        ),
        (
            drf.PROFILE,
            "POST",
            "/items",
            {"json": [1]},
            400,
            b'{"non_field_errors":["Invalid data. Expected a dictionary, but got '
            b'list."]}',
        ),
        (
            drf.PROFILE,
            "POST",
            "/baskets",
            {
                "json": {
                    "items": [{"name": "a", "qty": 1}, {"qty": "x"}],
                    "tags": [1, "y"],
                }
            },
            400,
            b'{"items":{"1":{"name":["This field is required."],"qty":["A valid '
            b'integer is required."]}},"tags":{"1":["A valid integer is required."]}}',
        ),
        (
            litestar.PROFILE,
            "GET",
            "/items/0",
            {},
            404,
            b'{"status_code":404,"detail":"no such item"}',
        ),
        (
            litestar.PROFILE,
            "GET",
            "/nope",
            {},
            404,
            b'{"status_code":404,"detail":"Not Found"}',
        ),
        (
            litestar.PROFILE,
            "DELETE",
            "/items/1",
            {},
            405,
            b'{"status_code":405,"detail":"Method Not Allowed"}',
        ),
        (
            litestar.PROFILE,
            "GET",
            "/secret",
            {},
            401,
            b'{"status_code":401,"detail":"Unauthorized"}',
        ),
        (
            litestar.PROFILE,
            "GET",
            "/items/9",
            {},
            500,
            b'{"status_code":500,"detail":"Internal Server Error"}',
        ),
        (
            litestar.PROFILE,
            "GET",
            "/items/1",
            {"query": "q=x"},
            400,
            b'{"status_code":400,"detail":"Validation failed for GET /items/1?q=x",'
            b'"extra":[{"message":"Expected `int`, got `str`","key":"q",'
            b'"source":"query"}]}',
        ),
        (
            litestar.PROFILE,
            "POST",
            "/items",
            {"json": {}},
            400,
            b'{"status_code":400,"detail":"Validation failed for POST /items",'
            b'"extra":[{"message":"Object missing required field `name`",'
            b'"key":"data","source":"body"}]}',
        ),
        (
            litestar.PROFILE,
            "POST",
            "/baskets",
            {"json": {"items": [{"name": "a", "qty": "x"}], "tags": []}},
            400,
            b'{"status_code":400,"detail":"Validation failed for POST /baskets",'
            b'"extra":[{"message":"Expected `int`, got `str`","key":"items[0].qty",'
            b'"source":"body"}]}',
        ),
    ],
)
async def test_the_answer_is_the_frameworks(
    profile: Profile,
    method: str,
    path: str,
    options: dict[str, Any],
    status: int,
    body: bytes,
) -> None:
    reply = await call(profile, method, path, **options)
    assert (reply.status, reply.raw) == (status, body)


async def test_drf_messages_for_each_rule() -> None:
    sent = {
        "code": "a",
        "limit": 11,
        "ratio": "x",
        "on": "x",
        "seen": "x",
        "day": "x",
        "tags": [1],
        "label": {},
        "item": [1],
    }
    reply = await call(drf.PROFILE, "POST", "/rules", json=sent)
    assert reply.status == 400
    assert reply.body == {
        "code": ["Ensure this field has at least 3 characters."],
        "limit": ["Ensure this value is less than or equal to 10."],
        "ratio": ["A valid number is required."],
        "on": ["Must be a valid boolean."],
        "seen": [
            "Datetime has wrong format. Use one of these formats instead: "
            "YYYY-MM-DDThh:mm[:ss[.uuuuuu]][+HH:MM|-HH:MM|Z]."
        ],
        "day": ["Date has wrong format. Use one of these formats instead: YYYY-MM-DD."],
        "tags": ["Ensure this field has at least 2 elements."],
        "label": ["Not a valid string."],
        "item": {
            "non_field_errors": ["Invalid data. Expected a dictionary, but got list."]
        },
    }


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (fastapi.PROFILE, b'"at":"2026-01-02T03:04:05.123456+00:00"'),
        (drf.PROFILE, b'"at":"2026-01-02T03:04:05.123456Z"'),
        (litestar.PROFILE, b'"at":"2026-01-02T03:04:05.123456Z"'),
    ],
)
async def test_the_datetime_form(profile: Profile, expected: bytes) -> None:
    reply = await call(profile, "GET", "/items/1")
    assert expected in reply.raw
    assert "tè".encode() in reply.raw


@pytest.mark.parametrize(
    ("profile", "status"),
    [(fastapi.PROFILE, "422"), (drf.PROFILE, "400"), (litestar.PROFILE, "400")],
)
def test_the_openapi_document_names_the_validation_status(
    profile: Profile, status: str
) -> None:
    operation = application(profile).openapi()["paths"]["/items"]["post"]
    assert operation["responses"][status]["description"] == "Validation error"
    assert ("422" in operation["responses"]) == (status == "422")


class FromFastAPI(fastapi.Schema):
    qty: int


class FromDRF(drf.Schema):
    qty: int


class FromLitestar(litestar.Schema):
    qty: int


@pytest.mark.parametrize("schema", [FromFastAPI, FromDRF, FromLitestar])
def test_the_schema_base_reads_loose_input(schema: type[Schema]) -> None:
    result = schema.validate({"qty": "5", "extra": 1})
    assert getattr(result, "qty", None) == 5


@pytest.mark.parametrize("status", [200, 500, "400", True])
def test_a_validation_status_is_a_client_error(status: Any) -> None:
    with pytest.raises(ValueError, match="validation_status"):
        ErrorContract(body=drf.DRFError, code_field=None, validation_status=status)


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
async def test_a_rejected_credential_keeps_its_text(profile: Profile) -> None:
    reply = await call(
        profile, "GET", "/secret", headers={"authorization": "Bearer no"}
    )
    assert reply.status == 401
    assert b"Invalid credentials." in reply.raw


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
async def test_a_good_request_is_untouched(profile: Profile) -> None:
    reply = await call(profile, "POST", "/items", json={"name": "a", "qty": 2})
    assert (reply.status, reply.body) == (200, {"name": "a", "qty": 2})
