"""``errors.pydantic_entries``: validation problems as pydantic-style entries."""

import pytest

from hinoki.errors import ErrorDetail, pydantic_entries


def detail(
    code: str,
    *,
    expected: str | None = None,
    got: str | None = None,
    ctx: dict[str, object] | None = None,
    loc: tuple[str | int, ...] = ("body", "payload", "count"),
    message: str = "m",
) -> ErrorDetail:
    return ErrorDetail(
        "count", code, message, expected=expected, got=got, ctx=ctx, loc=loc
    )


CASES: list[tuple[ErrorDetail, str, str, dict[str, object] | None]] = [
    (detail("required"), "missing", "Field required", None),
    (
        detail("type", expected="int", got="string"),
        "int_parsing",
        "Input should be a valid integer, unable to parse string as an integer",
        None,
    ),
    (
        detail("type", expected="int", got="bool"),
        "int_type",
        "Input should be a valid integer",
        None,
    ),
    (
        detail("type", expected="int", got="number"),
        "int_from_float",
        "Input should be a valid integer, got a number with a fractional part",
        None,
    ),
    (
        detail("type", expected="float", got="string"),
        "float_parsing",
        "Input should be a valid number, unable to parse string as a number",
        None,
    ),
    (
        detail("type", expected="bool", got="string"),
        "bool_parsing",
        "Input should be a valid boolean, unable to interpret input",
        None,
    ),
    (
        detail("type", expected="bool", got="number"),
        "bool_type",
        "Input should be a valid boolean",
        None,
    ),
    (
        detail("type", expected="str", got="number"),
        "string_type",
        "Input should be a valid string",
        None,
    ),
    (
        detail("type", expected="array", got="string"),
        "list_type",
        "Input should be a valid list",
        None,
    ),
    (
        detail("type", expected="object", got="array"),
        "dict_type",
        "Input should be a valid dictionary or object to extract fields from",
        None,
    ),
    (
        detail("uuid", expected="uuid", got="string"),
        "uuid_parsing",
        "Input should be a valid UUID",
        None,
    ),
    (
        detail("ge", ctx={"ge": 1}),
        "greater_than_equal",
        "Input should be greater than or equal to 1",
        {"ge": 1},
    ),
    (
        detail("le", ctx={"le": 9}),
        "less_than_equal",
        "Input should be less than or equal to 9",
        {"le": 9},
    ),
    (
        detail("gt", ctx={"gt": 0}),
        "greater_than",
        "Input should be greater than 0",
        {"gt": 0},
    ),
    (
        detail("lt", ctx={"lt": 5}),
        "less_than",
        "Input should be less than 5",
        {"lt": 5},
    ),
    (
        detail("min_length", expected="str", ctx={"min_length": 2}),
        "string_too_short",
        "String should have at least 2 characters",
        {"min_length": 2},
    ),
    (
        detail("max_length", expected="str", ctx={"max_length": 1}),
        "string_too_long",
        "String should have at most 1 character",
        {"max_length": 1},
    ),
    (
        detail("min_length", expected="array", ctx={"min_length": 1}),
        "too_short",
        "List should have at least 1 item",
        {"min_length": 1},
    ),
    (
        detail("max_length", expected="array", ctx={"max_length": 3}),
        "too_long",
        "List should have at most 3 items",
        {"max_length": 3},
    ),
    (
        detail("one_of"),
        "literal_error",
        "Input should be one of the allowed values",
        None,
    ),
    (
        detail("pattern"),
        "string_pattern_mismatch",
        "String should match the required pattern",
        None,
    ),
    (
        detail("extra_forbidden"),
        "extra_forbidden",
        "Extra inputs are not permitted",
        None,
    ),
    (
        detail("datetime"),
        "datetime_parsing",
        "Input should be a valid datetime",
        None,
    ),
]


@pytest.mark.parametrize(("problem", "kind", "message", "ctx"), CASES)
def test_each_code_maps_to_its_pydantic_entry(
    problem: ErrorDetail, kind: str, message: str, ctx: dict[str, object] | None
) -> None:
    (entry,) = pydantic_entries([problem])
    expected: dict[str, object] = {
        "type": kind,
        "loc": ["body", "payload", "count"],
        "msg": message,
    }
    if ctx is not None:
        expected["ctx"] = ctx
    assert entry == expected


def test_an_unknown_code_becomes_a_value_error_with_its_own_message() -> None:
    (entry,) = pydantic_entries([detail("weird", message="odd thing")])
    assert (entry["type"], entry["msg"]) == ("value_error", "odd thing")


def test_a_union_problem_is_a_generic_value_error() -> None:
    (entry,) = pydantic_entries(
        [detail("union", message="does not match any allowed type")]
    )
    assert entry["type"] == "value_error"


def test_without_a_location_the_path_is_split() -> None:
    problem = ErrorDetail("items[1].name", "required", "field is required")
    (entry,) = pydantic_entries([problem])
    assert entry["loc"] == ["items", 1, "name"]


def test_the_entries_keep_the_order_of_the_problems() -> None:
    first, second = detail("required"), detail("extra_forbidden")
    assert [e["type"] for e in pydantic_entries([first, second])] == [
        "missing",
        "extra_forbidden",
    ]
