"""``ErrorContract``: the OpenAPI error body that matches the app's formatter."""

import json
from typing import Annotated, Any

import pytest

from hinoki import Hinoki, Schema, errors, http
from hinoki.errors import ErrorContract
from hinoki.fields import Field
from hinoki.testing import ASGIClient

NotFound = errors.define("NoSuchThing", code="011_001", status=404, message="Gone")
Denied = errors.define("Denied", code="011_002", status=404, message="Denied")


class Entry(Schema):
    type: Annotated[str, Field(max_length=64)]
    msg: Annotated[str, Field(max_length=500)]


class Reference(Schema):
    error_id: Annotated[str, Field(max_length=16)]
    error_description: Annotated[str, Field(max_length=500)]


class ReferenceValidation(Schema):
    detail: list[Entry]


@http.get("/thing", errors=(NotFound, Denied))
async def thing() -> dict[str, int]:
    return {}


@http.post("/thing")
async def make(body: Entry) -> dict[str, int]:
    return {}


def contract() -> ErrorContract:
    return ErrorContract(
        body=Reference, code_field="error_id", validation_body=ReferenceValidation
    )


def document(error_contract: ErrorContract | None = None) -> dict[str, Any]:
    app = Hinoki(include=[thing, make], error_contract=error_contract)
    return app.openapi()


def test_without_a_contract_the_document_is_unchanged() -> None:
    plain = document()
    schemas = plain["components"]["schemas"]
    assert schemas["Error"]["properties"]["error"]["type"] == "string"
    assert set(schemas["ValidationError"]["properties"]) == {"error", "details"}
    again = document(None)
    assert json.dumps(plain, sort_keys=True) == json.dumps(again, sort_keys=True)


def test_the_error_component_is_the_contract_body() -> None:
    schemas = document(contract())["components"]["schemas"]
    assert set(schemas["Error"]["properties"]) == {"error_id", "error_description"}
    assert schemas["Error"]["required"] == ["error_id", "error_description"]


def test_declared_codes_are_the_enum_under_the_code_field() -> None:
    responses = document(contract())["paths"]["/thing"]["get"]["responses"]
    schema = responses["404"]["content"]["application/json"]["schema"]
    assert schema["allOf"][1]["properties"] == {
        "error_id": {"enum": ["011_001", "011_002"]}
    }


def test_the_422_response_uses_the_validation_body() -> None:
    doc = document(contract())
    schemas = doc["components"]["schemas"]
    assert set(schemas["ValidationError"]["properties"]) == {"detail"}
    reply = doc["paths"]["/thing"]["post"]["responses"]["422"]
    assert reply["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ValidationError"
    }
    assert "Entry" in schemas


def test_a_contract_without_a_validation_body_keeps_the_default_422() -> None:
    only_body = ErrorContract(body=Reference, code_field="error_id")
    schemas = document(only_body)["components"]["schemas"]
    assert set(schemas["ValidationError"]["properties"]) == {"error", "details"}


def test_the_contract_validates_its_arguments() -> None:
    with pytest.raises(ValueError, match="code_field"):
        ErrorContract(body=Reference, code_field="nope")
    with pytest.raises(TypeError, match="Schema"):
        ErrorContract(body=dict, code_field="error_id")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="error_contract"):
        Hinoki(error_contract="x")  # type: ignore[arg-type]


async def test_the_runtime_answer_is_untouched_by_the_contract() -> None:
    with_contract = Hinoki(include=[thing], error_contract=contract())
    plain = Hinoki(include=[thing])
    async with ASGIClient(with_contract) as a, ASGIClient(plain) as b:
        left = await a.get("/missing")
        right = await b.get("/missing")
    assert (left.status, left.body["error"]) == (right.status, right.body["error"])


def test_a_contract_without_a_code_field_lists_no_enum() -> None:
    plain = ErrorContract(body=Reference, code_field=None)
    responses = document(plain)["paths"]["/thing"]["get"]["responses"]
    schema = responses["404"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/Error"}
    assert "Gone" in responses["404"]["description"]


def test_the_default_code_field_is_still_error() -> None:
    assert ErrorContract(body=Entry, code_field="type").code_field == "type"
    assert ErrorContract.__dataclass_fields__["code_field"].default == "error"
