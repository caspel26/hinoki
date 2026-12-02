"""``errors.pydantic_entries``: validation problems as pydantic-style entries."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

import pytest

from hinoki import Field, Schema
from hinoki.errors import ErrorDetail, ValidationError, pydantic_entries
from hinoki.schemaconfig import SchemaConfig, SchemaExtra


class Probe(Schema, config=SchemaConfig(extra=SchemaExtra.FORBID)):
    count: Annotated[int, Field(ge=1, le=9)]
    gt_lt: Annotated[int, Field(gt=0, lt=5)] = 1
    ratio: float = 1.0
    flag: bool = False
    label: Annotated[str, Field(min_length=2, max_length=4)] = "ab"
    pattern_s: Annotated[str, Field(pattern=r"^[a-z]+$")] = "ab"
    choice: Literal["a", "b"] = "a"
    tags: Annotated[list[int], Field(min_length=1, max_length=3)] | None = None
    meta: dict[str, int] | None = None
    uid: UUID | None = None
    when: datetime | None = None
    day: date | None = None


def validated_problem(payload: dict[str, object]) -> ErrorDetail:
    with pytest.raises(ValidationError) as exc_info:
        Probe.validate(payload)
    (problem,) = exc_info.value.details
    return problem.under("payload", "body")


CASES: list[tuple[dict[str, object], str, str, dict[str, object] | None]] = [
    ({}, "missing", "Field required", None),
    (
        {"count": "x"},
        "int_parsing",
        "Input should be a valid integer, unable to parse string as an integer",
        None,
    ),
    ({"count": True}, "int_type", "Input should be a valid integer", None),
    (
        {"count": 1.5},
        "int_from_float",
        "Input should be a valid integer, got a number with a fractional part",
        None,
    ),
    (
        {"count": 1, "ratio": "x"},
        "float_parsing",
        "Input should be a valid number, unable to parse string as a number",
        None,
    ),
    (
        {"count": 1, "flag": "x"},
        "bool_parsing",
        "Input should be a valid boolean, unable to interpret input",
        None,
    ),
    ({"count": 1, "flag": 2}, "bool_type", "Input should be a valid boolean", None),
    ({"count": 1, "label": 2}, "string_type", "Input should be a valid string", None),
    ({"count": 1, "tags": "x"}, "list_type", "Input should be a valid list", None),
    (
        {"count": 1, "meta": []},
        "dict_type",
        "Input should be a valid dictionary or object to extract fields from",
        None,
    ),
    ({"count": 1, "uid": "nope"}, "uuid_parsing", "Input should be a valid UUID", None),
    (
        {"count": 0},
        "greater_than_equal",
        "Input should be greater than or equal to 1",
        {"ge": 1},
    ),
    (
        {"count": 10},
        "less_than_equal",
        "Input should be less than or equal to 9",
        {"le": 9},
    ),
    (
        {"count": 1, "gt_lt": 0},
        "greater_than",
        "Input should be greater than 0",
        {"gt": 0},
    ),
    ({"count": 1, "gt_lt": 5}, "less_than", "Input should be less than 5", {"lt": 5}),
    (
        {"count": 1, "label": "a"},
        "string_too_short",
        "String should have at least 2 characters",
        {"min_length": 2},
    ),
    (
        {"count": 1, "label": "abcde"},
        "string_too_long",
        "String should have at most 4 characters",
        {"max_length": 4},
    ),
    (
        {"count": 1, "tags": []},
        "too_short",
        "List should have at least 1 item",
        {"min_length": 1},
    ),
    (
        {"count": 1, "tags": [1, 2, 3, 4]},
        "too_long",
        "List should have at most 3 items",
        {"max_length": 3},
    ),
    (
        {"count": 1, "choice": "c"},
        "literal_error",
        "Input should be one of the allowed values",
        None,
    ),
    (
        {"count": 1, "pattern_s": "123"},
        "string_pattern_mismatch",
        "String should match the required pattern",
        None,
    ),
    (
        {"count": 1, "extra": 1},
        "extra_forbidden",
        "Extra inputs are not permitted",
        None,
    ),
    (
        {"count": 1, "when": "not-a-date"},
        "datetime_parsing",
        "Input should be a valid datetime",
        None,
    ),
]


@pytest.mark.parametrize(("payload", "kind", "message", "ctx"), CASES)
def test_each_code_maps_to_its_pydantic_entry(
    payload: dict[str, object], kind: str, message: str, ctx: dict[str, object] | None
) -> None:
    problem = validated_problem(payload)
    (entry,) = pydantic_entries([problem])
    expected: dict[str, object] = {
        "type": kind,
        "loc": list(problem.loc),
        "msg": message,
    }
    if ctx is not None:
        expected["ctx"] = ctx
    assert entry == expected


def test_an_unknown_code_becomes_a_value_error_with_its_own_message() -> None:
    (entry,) = pydantic_entries([ErrorDetail("count", "weird", "odd thing")])
    assert (entry["type"], entry["msg"]) == ("value_error", "odd thing")


def test_a_union_problem_is_a_generic_value_error() -> None:
    class UnionProbe(Schema):
        value: int | bool

    with pytest.raises(ValidationError) as exc_info:
        UnionProbe.validate({"value": "nope"})
    (entry,) = pydantic_entries(exc_info.value.details)
    assert entry["type"] == "value_error"


def test_without_a_location_the_path_is_split() -> None:
    problem = ErrorDetail("items[1].name", "required", "field is required")
    (entry,) = pydantic_entries([problem])
    assert entry["loc"] == ["items", 1, "name"]


def test_the_entries_keep_the_order_of_the_problems() -> None:
    with pytest.raises(ValidationError) as exc_info:
        Probe.validate({"extra": 1})
    assert [e["type"] for e in pydantic_entries(exc_info.value.details)] == [
        "extra_forbidden",
        "missing",
    ]
