"""Structured validation problems: ``ErrorDetail`` fields and the default body."""

import json
from typing import Annotated

import pytest

from hinoki import Hinoki, Schema, errors, http
from hinoki.errors import ErrorDetail, ErrorEvent
from hinoki.fields import Field
from hinoki.http import Response
from hinoki.testing import ASGIClient


class Counted(Schema):
    count: int
    flag: bool = False
    name: Annotated[str, Field(min_length=2, max_length=4)] = "ab"
    tags: list[int] | None = None
    amount: Annotated[int, Field(ge=1, le=10)] = 1


@http.post("/counted")
async def counted(body: Counted) -> dict[str, int]:
    return {"count": body.count}


def problems_of(data: object) -> list[ErrorDetail]:
    try:
        Counted.validate(data)
    except errors.ValidationError as exc:
        return exc.details
    raise AssertionError("expected a ValidationError")


def test_the_positional_three_argument_form_still_works() -> None:
    detail = ErrorDetail("a", "type", "bad")
    assert (detail.expected, detail.got, detail.ctx, detail.loc) == (
        None,
        None,
        None,
        (),
    )


def test_a_type_mismatch_reports_what_was_expected_and_received() -> None:
    (detail,) = problems_of({"count": "x"})
    assert (detail.path, detail.code) == ("count", "type")
    assert (detail.expected, detail.got) == ("int", "string")
    assert detail.ctx is None


def test_the_received_kind_is_named_without_the_value() -> None:
    kinds = {
        "bool": problems_of({"count": True})[0],
        "array": problems_of({"count": [1]})[0],
        "object": problems_of({"count": {"a": 1}})[0],
        "number": problems_of({"count": 1.5})[0],
    }
    assert {k: d.got for k, d in kinds.items()} == {
        "bool": "bool",
        "array": "array",
        "object": "object",
        "number": "number",
    }
    assert all("1.5" not in repr(d.ctx) for d in kinds.values())


def test_null_is_its_own_code_not_a_type_mismatch() -> None:
    (detail,) = problems_of({"count": None})
    assert (detail.code, detail.expected, detail.got) == ("null", None, None)


def test_expected_names_the_declared_type() -> None:
    assert problems_of({"count": 1, "flag": "x"})[0].expected == "bool"
    assert problems_of({"count": 1, "name": 5})[0].expected == "str"
    assert problems_of({"count": 1, "tags": 5})[0].expected == "array"
    assert problems_of(5)[0].expected == "object"


def test_a_numeric_bound_carries_its_limit_in_ctx() -> None:
    low = problems_of({"count": 1, "amount": 0})[0]
    high = problems_of({"count": 1, "amount": 11})[0]
    assert (low.code, low.ctx) == ("ge", {"ge": 1})
    assert (high.code, high.ctx) == ("le", {"le": 10})


def test_a_length_bound_carries_its_limit_in_ctx() -> None:
    short = problems_of({"count": 1, "name": "a"})[0]
    long = problems_of({"count": 1, "name": "abcde"})[0]
    assert (short.code, short.ctx, short.expected) == (
        "min_length",
        {"min_length": 2},
        "str",
    )
    assert (long.code, long.ctx) == ("max_length", {"max_length": 4})


def test_a_missing_field_has_no_expected_or_got() -> None:
    (detail,) = problems_of({})
    assert (detail.code, detail.path) == ("required", "count")
    assert (detail.expected, detail.got) == (None, None)


async def test_the_default_body_keeps_exactly_three_keys() -> None:
    async with ASGIClient(Hinoki(include=[counted])) as client:
        reply = await client.post("/counted", json={"count": "x", "amount": 0})
    assert reply.status == 422
    details = reply.body["details"]
    assert details
    assert all(set(item) == {"path", "code", "message"} for item in details)


async def test_the_formatter_receives_the_structured_problems_with_a_location() -> None:
    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    app = Hinoki(include=[counted], error_formatter=formatter)
    async with ASGIClient(app) as client:
        await client.post("/counted", json={"count": "x"})
    (event,) = seen
    (problem,) = event.problems
    assert problem.loc == ("body", "body", "count")
    assert (problem.expected, problem.got) == ("int", "string")
    assert [d["code"] for d in event.details or []] == ["type"]


async def test_a_nested_path_becomes_a_location_with_indexes() -> None:
    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    app = Hinoki(include=[counted], error_formatter=formatter)
    async with ASGIClient(app) as client:
        await client.post("/counted", json={"count": 1, "tags": [1, "x"]})
    assert seen[0].problems[0].loc == ("body", "body", "tags", 1)


async def test_non_validation_errors_have_no_problems() -> None:
    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    app = Hinoki(include=[counted], error_formatter=formatter)
    async with ASGIClient(app) as client:
        await client.get("/nope")
    assert seen[0].problems == ()


async def test_a_pydantic_style_formatter_gets_the_documented_entry() -> None:
    def formatter(event: ErrorEvent) -> Response | None:
        if event.status != 422:
            return None
        body = {"detail": errors.pydantic_entries(event.problems)}
        return Response(422, json.dumps(body), content_type="application/json")

    app = Hinoki(include=[counted], error_formatter=formatter)
    async with ASGIClient(app) as client:
        reply = await client.post("/counted", json={"count": "x"})
    assert reply.body == {
        "detail": [
            {
                "type": "int_parsing",
                "loc": ["body", "body", "count"],
                "msg": (
                    "Input should be a valid integer, "
                    "unable to parse string as an integer"
                ),
            }
        ]
    }


def test_bytes_length_violation_reports_bytes_expected_and_pydantic_entry() -> None:
    class Blob(Schema):
        data: Annotated[bytes, Field(min_length=4)]

    with pytest.raises(errors.ValidationError) as exc_info:
        Blob.validate({"data": "YWI="})  # b"ab"
    (detail,) = exc_info.value.details
    assert detail.code == "min_length"
    assert detail.expected == "bytes"
    assert errors.pydantic_entries(exc_info.value.details) == [
        {
            "type": "bytes_too_short",
            "loc": ["data"],
            "msg": "Data should have at least 4 bytes",
            "ctx": {"min_length": 4},
        }
    ]


async def test_scalar_path_and_query_params_include_loc_expected_and_got() -> None:
    seen: list[ErrorEvent] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event)
        return None

    @http.get("/items/{item_id}")
    async def get_item(item_id: int) -> dict[str, int]:
        return {"id": item_id}

    app = Hinoki(include=[get_item], error_formatter=formatter)
    async with ASGIClient(app) as client:
        reply = await client.get("/items/abc")
    assert reply.status == 422
    (problem,) = seen[0].problems
    assert problem.loc == ("path", "item_id")
    assert (problem.expected, problem.got) == ("int", "string")
    assert errors.pydantic_entries(seen[0].problems) == [
        {
            "type": "int_parsing",
            "loc": ["path", "item_id"],
            "msg": (
                "Input should be a valid integer, unable to parse string as an integer"
            ),
        }
    ]
