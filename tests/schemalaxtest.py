"""``SchemaConfig(coerce=Coerce.LAX)``: pydantic-style lax request parsing."""

import datetime as dt
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from hinoki import Hinoki, Schema, errors, http
from hinoki.errors import ErrorDetail
from hinoki.http import Query
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Coerce, SchemaConfig, SchemaExtra
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch


class Compat(Schema, config=SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)):
    """Project base: every request schema of the port inherits it."""


class AccessIn(Compat):
    count: int
    enabled: bool = False
    when: dt.datetime | None = None
    ident: uuid.UUID | None = None
    ratio: float = 0.0


class StrictIn(Schema):
    count: int
    enabled: bool = False


def validated(data: object) -> AccessIn:
    return AccessIn.validate(data)


def problem(data: object) -> ErrorDetail:
    with pytest.raises(errors.ValidationError) as caught:
        AccessIn.validate(data)
    return caught.value.details[0]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("5", 5), (" 5 ", 5), ("+5", 5), ("-5", -5), (5.0, 5), (5, 5)],
)
def test_ints_are_read_from_text_and_whole_floats(raw: object, expected: int) -> None:
    assert validated({"count": raw}).count == expected


@pytest.mark.parametrize("raw", [5.5, "5.5", "x", "", " ", "5x", True, None, [5]])
def test_what_does_not_convert_is_still_refused_as_a_type_problem(raw: object) -> None:
    found = problem({"count": raw})
    assert found.path == "count"
    assert found.code in {"type", "null"}


def test_a_fractional_float_reports_what_the_converter_needs() -> None:
    found = problem({"count": 5.5})
    assert (found.code, found.expected, found.got) == ("type", "int", "number")
    (entry,) = errors.pydantic_entries([found])
    assert entry["type"] == "int_from_float"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("yes", True),
        ("YES", True),
        ("on", True),
        ("t", True),
        ("y", True),
        ("1", True),
        (1, True),
        ("Off", False),
        ("no", False),
        ("false", False),
        ("f", False),
        ("0", False),
        (0, False),
        (True, True),
    ],
)
def test_bools_follow_the_lax_table(raw: object, expected: bool) -> None:
    assert validated({"count": 1, "enabled": raw}).enabled is expected


def test_a_bool_outside_the_table_is_a_type_problem() -> None:
    found = problem({"count": 1, "enabled": "2"})
    assert (found.code, found.expected, found.got) == ("type", "bool", "string")
    assert errors.pydantic_entries([found])[0]["type"] == "bool_parsing"
    assert problem({"count": 1, "enabled": 2}).code == "type"


def test_a_date_alone_is_midnight_utc() -> None:
    parsed = validated({"count": 1, "when": "2026-03-01"})
    assert parsed.when == dt.datetime(2026, 3, 1, tzinfo=dt.UTC)
    full = validated({"count": 1, "when": "2026-03-01T10:00:00+01:00"})
    assert full.when is not None
    assert full.when.hour == 10


def test_a_uuid_is_read_in_every_form_python_accepts() -> None:
    value = uuid.UUID("12345678-1234-5678-1234-567812345678")
    for raw in (
        str(value),
        f"{{{value}}}",
        value.hex,
        f"urn:uuid:{value}",
        f" {value} ",
        str(value).upper(),
    ):
        assert validated({"count": 1, "ident": raw}).ident == value
    assert problem({"count": 1, "ident": "nope"}).code == "uuid"


def test_floats_are_read_from_text() -> None:
    assert validated({"count": 1, "ratio": " 1.5 "}).ratio == 1.5
    assert validated({"count": 1, "ratio": "2"}).ratio == 2.0


def test_a_number_is_not_coerced_to_text() -> None:
    class Name(Compat):
        name: str

    with pytest.raises(errors.ValidationError):
        Name.validate({"name": 5})


def test_unknown_keys_are_ignored_by_the_project_base() -> None:
    assert validated({"count": "1", "unknown": 1}).count == 1


def test_a_strict_schema_refuses_the_same_inputs() -> None:
    for data in ({"count": "5"}, {"count": 5.0}, {"count": 1, "enabled": "yes"}):
        with pytest.raises(errors.ValidationError):
            StrictIn.validate(data)


def test_a_missing_field_is_still_required() -> None:
    found = problem({"enabled": "yes"})
    assert (found.code, found.path) == ("required", "count")


def test_nested_schemas_use_their_own_config() -> None:
    class Inner(Compat):
        n: int

    class Outer(Schema):
        inner: Inner
        plain: int

    parsed = Outer.validate({"inner": {"n": "3"}, "plain": 1})
    assert parsed.inner.n == 3
    with pytest.raises(errors.ValidationError) as caught:
        Outer.validate({"inner": {"n": 3}, "plain": "1"})
    assert [d.path for d in caught.value.details] == ["plain"]


def test_a_lax_schema_inside_a_strict_one_and_lists_of_lax_items() -> None:
    class Item(Compat):
        n: int

    class Bag(Schema):
        items: list[Item]

    assert [i.n for i in Bag.validate({"items": [{"n": "1"}, {"n": 2.0}]}).items] == [
        1,
        2,
    ]


def test_the_config_validates_its_coerce_argument() -> None:
    with pytest.raises(TypeError, match="coerce"):
        SchemaConfig(coerce="lax")  # type: ignore[arg-type]


def test_text_sources_use_the_lax_rules() -> None:
    parsed = AccessIn.validate_text({"count": [" 2 "], "enabled": ["Yes"]})
    assert (parsed.count, parsed.enabled) == (2, True)


def test_the_strict_text_rules_are_unchanged() -> None:
    with pytest.raises(errors.ValidationError):
        StrictIn.validate_text({"count": [" 2 "]})
    with pytest.raises(errors.ValidationError):
        StrictIn.validate_text({"count": ["2"], "enabled": ["Yes"]})
    assert StrictIn.validate_text({"count": ["2"], "enabled": ["true"]}).enabled


@http.post("/access")
async def access(body: AccessIn) -> dict[str, Any]:
    return {"count": body.count, "enabled": body.enabled}


class LaxQuery(Compat):
    limit: int = 10
    flag: bool = False


@http.get("/search")
async def search(params: Query[LaxQuery]) -> dict[str, Any]:
    return {"limit": params.limit, "flag": params.flag}


def app() -> Hinoki:
    return Hinoki(include=[access, search])


@asynccontextmanager
async def kiso(application: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(application, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_a_lax_body_is_accepted_on_asgi_and_kiso_with_the_same_answer() -> None:
    cases = [
        {"count": "5", "enabled": "yes", "unknown": 1},
        {"count": 5.5},
        {"enabled": True},
        {"count": 1, "enabled": "2"},
    ]
    async with ASGIClient(app()) as client, kiso(app()) as port:
        for body in cases:
            payload = json.dumps(body).encode()
            head = (
                f"content-type: application/json\r\ncontent-length: {len(payload)}\r\n"
            )
            served = await fetch(port, "POST", "/access", head, body=payload)
            local = await client.post("/access", json=body)
            assert served.status == local.status
            stripped = {k: v for k, v in served.json().items() if k != "request_id"}
            expected = {k: v for k, v in local.body.items() if k != "request_id"}
            assert stripped == expected
    async with ASGIClient(app()) as client:
        ok = await client.post("/access", json=cases[0])
        bad = await client.post("/access", json=cases[1])
    assert (ok.status, ok.body) == (200, {"count": 5, "enabled": True})
    assert bad.status == 422


async def test_a_lax_query_schema_reads_padded_and_loose_values() -> None:
    async with ASGIClient(app()) as client, kiso(app()) as port:
        local = await client.get("/search", query="limit=%202%20&flag=Yes")
        served = await fetch(port, "GET", "/search?limit=%202%20&flag=Yes")
    assert (local.status, local.body) == (200, {"limit": 2, "flag": True})
    assert (served.status, served.json()) == (200, {"limit": 2, "flag": True})


def test_openapi_marks_a_lax_schema_and_leaves_a_strict_one_alone() -> None:
    schemas = app().openapi()["components"]["schemas"]
    assert schemas["AccessIn"]["x-hinoki-coerce"] == "lax"
    assert schemas["AccessIn"]["properties"]["count"]["type"] == "integer"
    strict = Hinoki(include=[strict_route]).openapi()["components"]["schemas"]
    assert "x-hinoki-coerce" not in strict["StrictIn"]


@http.post("/strict")
async def strict_route(body: StrictIn) -> dict[str, int]:
    return {"count": body.count}


def test_manual_construction_of_lax_schema_coerces_fields() -> None:
    built = AccessIn(count="5", enabled="yes")  # type: ignore[arg-type]
    assert built.count == 5
    assert type(built.count) is int
    assert built.enabled is True


def test_lax_coerces_dict_values_and_unions_on_json() -> None:
    class LaxChild(Schema, config=SchemaConfig(coerce=Coerce.LAX)):
        count: int

    class LaxMap(Schema, config=SchemaConfig(coerce=Coerce.LAX)):
        counts: dict[str, int]
        union_val: int | bool

    class StrictWithLaxMap(Schema):
        children: dict[str, LaxChild]

    parsed = LaxMap.validate({"counts": {"a": "5"}, "union_val": "5"})
    assert parsed.counts == {"a": 5}
    assert parsed.union_val == 5
    assert type(parsed.union_val) is int

    nested = StrictWithLaxMap.validate({"children": {"one": {"count": "7"}}})
    assert nested.children["one"].count == 7
