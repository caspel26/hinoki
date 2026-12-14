"""``JsonObject``: dynamic JSON object return type, rules, OpenAPI and runtime."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

import hinoki.jsonvalue as jsonvalue_mod
import hinoki.schema as schema_mod
from hinoki import Hinoki, Schema, http
from hinoki.http.response import Response
from hinoki.jsonvalue import JsonSerializable
from hinoki.orm import Model, field
from hinoki.pagination import Page
from hinoki.renderers import JSONRenderer
from hinoki.rules import Actions, Project, RuleSet, Schemas, Status
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.nativelane import lane_refusal
from hinoki.schema import JsonObject, JsonValue
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

SETTINGS: JsonObject = {
    "theme": "light",
    "page_size": 25,
    "compact": False,
    "nested": {"ok": True, "tags": ["a", None]},
    "unicode": "café 日本語",
    "big": 123456789012345678901234567890,
    "pi": 3.5,
}


def nested_object(containers: int) -> JsonObject:
    """``containers`` nested dicts: 127 fits ``JsonValue``; 128 does not."""
    value: JsonSerializable = 1
    for _ in range(containers - 1):
        value = {"a": value}
    return {"root": value}


@http.get("/settings")
async def read_settings(fields: str = "") -> JsonObject:
    if not fields:
        return SETTINGS
    wanted = {name.strip() for name in fields.split(",") if name.strip()}
    return {key: value for key, value in SETTINGS.items() if key in wanted}


@http.get("/raw-dict")
async def read_raw_dict() -> dict[str, JsonValue]:
    return {"日本語": "café", "big": 10**30, "empty": None}


@http.get("/maybe")
async def maybe_object(present: bool = True) -> JsonObject | None:
    return {"ok": True} if present else None


@http.get("/paged")
async def paged_objects() -> Page[JsonObject]:
    return Page(items=[{"id": 1}, {"id": 2}], total=2, page=1, page_size=10)


@http.get("/native")
async def native_object() -> JsonObject:
    return {
        "big": 123456789012345678901234567890,
        "nested": {"ok": True},
        "pi": 3.5,
        "unicode": "café 日本語",
    }


def test_json_object_is_exported_alongside_json_value() -> None:
    assert schema_mod.JsonObject is jsonvalue_mod.JsonObject
    assert "JsonObject" in schema_mod.__all__


async def test_asgi_sparse_fields_and_dynamic_json_object_responses() -> None:
    app = Hinoki(include=[read_settings, read_raw_dict, maybe_object, paged_objects])
    async with ASGIClient(app) as client:
        full = await client.get("/settings")
        assert full.status == 200
        assert full.body == SETTINGS

        sparse = await client.get("/settings", query="fields=theme,unicode,big")
        assert sparse.status == 200
        assert sparse.body == {
            "theme": "light",
            "unicode": "café 日本語",
            "big": 123456789012345678901234567890,
        }

        raw = await client.get("/raw-dict")
        assert raw.status == 200
        assert raw.body == {"日本語": "café", "big": 10**30, "empty": None}

        present = await client.get("/maybe", query="present=true")
        assert present.status == 200
        assert present.body == {"ok": True}

        absent = await client.get("/maybe", query="present=false")
        assert absent.status == 204

        paged = await client.get("/paged")
        assert paged.status == 200
        assert paged.body["items"] == [{"id": 1}, {"id": 2}]


@pytest.mark.parametrize(
    "bad_value",
    [
        [1, 2],
        "text",
        42,
        None,
        {1: "a"},
        {"nested": {2: "b"}},
        {"a\x00b": 1},
        {"a": "bad\x00value"},
        {"\ud800": 1},
        {"a": "\ud800"},
        {"bad": float("nan")},
        {"bad": float("inf")},
        {"bad": float("-inf")},
        {"nested": {"bad": float("nan")}},
        {"bad": Decimal("NaN")},
        {"bad": Decimal("Infinity")},
        {"nested": [object()]},
        nested_object(128),
    ],
)
async def test_response_check_rejects_invalid_json_objects(bad_value: Any) -> None:
    @http.get("/bad-alias")
    async def bad_alias() -> JsonObject:
        return bad_value  # type: ignore[no-any-return]

    @http.get("/bad-dict")
    async def bad_dict() -> dict[str, JsonValue]:
        return bad_value  # type: ignore[no-any-return]

    app = Hinoki(include=[bad_alias, bad_dict])
    async with ASGIClient(app) as client:
        for path in ("/bad-alias", "/bad-dict"):
            res = await client.get(path)
            assert res.status == 500
            assert res.body["error"] == "internal_error"


@pytest.mark.parametrize(
    "strict_only_bad",
    [
        {"bad": {1, 2}},
        {"bad": date(2026, 1, 1)},
    ],
)
async def test_strict_json_value_dict_still_rejects_non_primitives(
    strict_only_bad: Any,
) -> None:
    @http.get("/strict-bad")
    async def strict_bad() -> dict[str, JsonValue]:
        return strict_only_bad  # type: ignore[no-any-return]

    app = Hinoki(include=[strict_bad])
    async with ASGIClient(app) as client:
        res = await client.get("/strict-bad")
        assert res.status == 500
        assert res.body["error"] == "internal_error"


async def test_json_object_rejects_orm_model_instances() -> None:
    class Row(Model, table="json_obj_row"):
        id: int = field(primary_key=True, default=1)
        name: str = "x"

    @http.get("/bad-model")
    async def bad_model() -> JsonObject:
        return {"row": Row(id=1, name="x")}  # type: ignore[dict-item]

    app = Hinoki(include=[bad_model])
    async with ASGIClient(app) as client:
        res = await client.get("/bad-model")
        assert res.status == 500
        assert res.body["error"] == "internal_error"


async def test_json_object_supports_renderer_native_types_with_utc_z() -> None:
    row_id = UUID("12345678-1234-5678-1234-567812345678")
    created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    @http.get("/rich", renderers=[JSONRenderer(datetime_utc="Z")])
    async def rich() -> JsonObject:
        return {
            "id": row_id,
            "created_at": created_at,
            "day": date(2026, 1, 2),
            "amount": Decimal("12.34"),
            "blob": b"abc",
            "nested": [{"view": memoryview(b"xyz")}],
        }

    app = Hinoki(include=[rich], openapi_url="/openapi.json")
    document = app.openapi()
    assert document["paths"]["/rich"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"] == {"type": "object", "additionalProperties": True}

    async with ASGIClient(app) as client:
        res = await client.get("/rich")
        assert res.status == 200
        assert res.body == {
            "id": "12345678-1234-5678-1234-567812345678",
            "created_at": "2026-01-02T03:04:05Z",
            "day": "2026-01-02",
            "amount": "12.34",
            "blob": "YWJj",
            "nested": [{"view": "eHl6"}],
        }


async def test_response_check_accepts_max_depth_json_object() -> None:
    deep = nested_object(127)

    @http.get("/deep")
    async def deep_handler() -> JsonObject:
        return deep

    app = Hinoki(include=[deep_handler])
    async with ASGIClient(app) as client:
        res = await client.get("/deep")
        assert res.status == 200
        assert res.body == deep


class Leaky(Schema):
    password_hash: str


def test_rules_accept_json_object_and_reject_arbitrary_dict() -> None:
    @http.get("/with-escape")
    async def with_escape() -> JsonObject | Response:
        return {"ok": True}

    @http.get("/plain-dict")
    async def plain_dict() -> dict[str, str]:
        return {"a": "b"}

    @http.get("/leaky-union")
    async def leaky_union() -> JsonObject | Leaky:
        return {"ok": True}

    app = Hinoki(
        include=[read_settings, read_raw_dict, maybe_object, paged_objects, with_escape]
    )
    ruleset = RuleSet(
        Actions.require_return_type(),
        Schemas.forbid_exposure("password_hash"),
    )
    assert ruleset.run(Project(app)) == []

    opaque_app = Hinoki(include=[plain_dict])
    opaque_found = RuleSet(Schemas.forbid_exposure("password_hash")).run(
        Project(opaque_app)
    )
    assert [d.status for d in opaque_found] == [Status.UNVERIFIABLE]

    leaky_app = Hinoki(include=[leaky_union])
    leaky_found = RuleSet(Schemas.forbid_exposure("password_hash")).run(
        Project(leaky_app)
    )
    assert [d.status for d in leaky_found] == [Status.VIOLATED]
    assert "Leaky.password_hash" in leaky_found[0].message


def test_openapi_documents_json_object_as_object_with_additional_properties() -> None:
    app = Hinoki(
        include=[read_settings, read_raw_dict, paged_objects],
        openapi_url="/openapi.json",
    )
    document = app.openapi()
    settings_schema = document["paths"]["/settings"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert settings_schema == {"type": "object", "additionalProperties": True}

    raw_schema = document["paths"]["/raw-dict"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert raw_schema == {"type": "object", "additionalProperties": {}}

    paged_ref = document["paths"]["/paged"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["$ref"]
    page_name = paged_ref.rsplit("/", 1)[-1]
    page_items = document["components"]["schemas"][page_name]["properties"]["items"][
        "items"
    ]
    assert page_items == {"type": "object", "additionalProperties": True}


def test_json_object_works_as_a_schema_field() -> None:
    class Envelope(Schema):
        meta: JsonObject

    env = Envelope.validate({"meta": {"k": [1, None, "café"]}})
    assert env.meta == {"k": [1, None, "café"]}
    assert env.dump() == {"meta": {"k": [1, None, "café"]}}


async def test_kiso_renders_json_object_natively_and_enforces_contract() -> None:
    @http.get("/bad-nan")
    async def bad_nan() -> JsonObject:
        return {"bad": float("nan")}

    @http.get("/bad-kind")
    async def bad_kind() -> JsonObject:
        return [1, 2]  # type: ignore[return-value]

    app = Hinoki(include=[native_object, bad_nan, bad_kind])
    assert lane_refusal(app.bindings[0]) is None

    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        good = await fetch(port, "GET", "/native")
        nan_res = await fetch(port, "GET", "/bad-nan")
        kind_res = await fetch(port, "GET", "/bad-kind")
    finally:
        await worker.stop()

    assert good.status == 200
    assert good.body == (
        b'{"big":123456789012345678901234567890,"nested":{"ok":true},'
        b'"pi":3.5,"unicode":"caf\xc3\xa9 \xe6\x97\xa5\xe6\x9c\xac\xe8\xaa\x9e"}'
    )
    assert nan_res.status == 500
    assert kind_res.status == 500
