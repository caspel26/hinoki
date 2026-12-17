"""The port answers what the exported OpenAPI document says the old API answers.

``openapi.json`` is the document of ``old_app/api.py`` (never imported here). Each
case below sends a request to the port and checks the status against the
document's responses, the body against the document's schema and, for errors,
against the exact bytes the ``django-ninja`` profile writes (``, `` and ``: ``
separators, ``detail`` bodies, ``Unauthorized``).
"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ninja_port.main import app

from hinoki.__main__ import main
from hinoki.testing import ASGIClient

ROOT = Path(__file__).parents[1]
DOCUMENT = json.loads((ROOT / "openapi.json").read_text())
AUTH = {"authorization": "Bearer demo-token"}  # synthetic
INT_PARSING = "Input should be a valid integer, unable to parse string as an integer"


@pytest.fixture
async def client() -> AsyncIterator[ASGIClient]:
    async with ASGIClient(app) as client:
        yield client


def body(response: Any) -> Any:
    """The JSON of a response, read from the raw bytes."""
    return json.loads(response.raw)


def conforms(value: Any, schema: dict[str, Any]) -> bool:
    """A check of the subset of JSON Schema this document uses."""
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[1]
        schema = DOCUMENT["components"]["schemas"][name]
    return CHECKS[schema["type"]](value, schema)


def is_array(value: Any, schema: dict[str, Any]) -> bool:
    return isinstance(value, list) and all(conforms(v, schema["items"]) for v in value)


def is_object(value: Any, schema: dict[str, Any]) -> bool:
    properties = schema.get("properties", {})
    return (
        isinstance(value, dict)
        and set(schema.get("required", ())) <= set(value)
        and all(conforms(v, properties[k]) for k, v in value.items() if k in properties)
    )


def is_integer(value: Any, schema: dict[str, Any]) -> bool:
    return isinstance(value, int) and schema.get(
        "minimum", value
    ) <= value <= schema.get("maximum", value)


def is_string(value: Any, schema: dict[str, Any]) -> bool:
    return isinstance(value, str) and len(value) <= schema.get("maxLength", len(value))


CHECKS = {
    "array": is_array,
    "object": is_object,
    "integer": is_integer,
    "string": is_string,
}


def documented(method: str, path: str, status: int) -> dict[str, Any] | None:
    responses = DOCUMENT["paths"][path][method]["responses"]
    if str(status) not in responses:
        return None
    return responses[str(status)]["content"]["application/json"]["schema"]  # type: ignore[no-any-return]


def test_the_port_has_the_operations_of_the_document() -> None:
    ported = app.openapi()["paths"]

    for path, operations in DOCUMENT["paths"].items():
        for method, operation in operations.items():
            twin = ported[path][method]
            assert twin["operationId"] == operation["operationId"]
            assert bool(twin.get("security")) == bool(operation.get("security"))
            assert set(operation["responses"]) <= set(twin["responses"])


async def test_a_list_is_a_page_of_books(client: ASGIClient) -> None:
    response = await client.get("/api/books")

    schema = documented("get", "/api/books", response.status)
    assert response.status == 200
    assert schema is not None
    assert conforms(body(response), schema)
    assert body(response) == {
        "items": [{"id": 1, "title": "The Pillow Book", "pages": 240}],
        "count": 1,
    }


async def test_limit_and_offset_page_the_list(client: ASGIClient) -> None:
    await client.post(
        "/api/books", json={"title": "Kokoro", "pages": 300}, headers=AUTH
    )

    response = await client.get("/api/books", query="limit=1&offset=1")

    assert body(response)["count"] == 2
    assert [book["title"] for book in body(response)["items"]] == ["Kokoro"]


async def test_a_create_answers_201_with_the_new_book(client: ASGIClient) -> None:
    response = await client.post(
        "/api/books", json={"title": "Kokoro", "pages": 300}, headers=AUTH
    )

    schema = documented("post", "/api/books", response.status)
    assert response.status == 201
    assert schema is not None
    assert conforms(body(response), schema)
    assert body(response) == {"id": 2, "title": "Kokoro", "pages": 300}


async def test_a_missing_book_is_the_documented_404(client: ASGIClient) -> None:
    response = await client.get("/api/books/99")

    schema = documented("get", "/api/books/{book_id}", response.status)
    assert response.status == 404
    assert schema is not None
    assert conforms(body(response), schema)
    assert response.raw == b'{"detail": "Book not found"}'


async def test_a_wrong_path_value_is_a_422_in_the_profile_format(
    client: ASGIClient,
) -> None:
    response = await client.get("/api/books/x")

    assert response.status == 422
    assert body(response) == {
        "detail": [
            {"type": "int_parsing", "loc": ["path", "book_id"], "msg": INT_PARSING}
        ]
    }


async def test_a_body_below_its_bound_names_the_payload_parameter(
    client: ASGIClient,
) -> None:
    response = await client.post(
        "/api/books", json={"title": "Kokoro", "pages": 0}, headers=AUTH
    )

    assert response.status == 422
    assert body(response) == {
        "detail": [
            {
                "type": "greater_than_equal",
                "loc": ["body", "payload", "pages"],
                "msg": "Input should be greater than or equal to 1",
                "ctx": {"ge": 1},
            }
        ]
    }


async def test_a_query_value_out_of_range_is_named_by_its_parameter(
    client: ASGIClient,
) -> None:
    response = await client.get("/api/books", query="limit=0")

    assert response.status == 422
    (problem,) = body(response)["detail"]
    assert problem["loc"] == ["query", "limit"]
    assert problem["type"] == "greater_than_equal"


async def test_a_missing_or_rejected_credential_is_unauthorized(
    client: ASGIClient,
) -> None:
    body = {"title": "Kokoro", "pages": 300}

    missing = await client.post("/api/books", json=body)
    rejected = await client.post(
        "/api/books", json=body, headers={"authorization": "Bearer wrong"}
    )

    assert missing.status == rejected.status == 401
    assert missing.raw == rejected.raw == b'{"detail": "Unauthorized"}'


def test_the_project_passes_its_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(ROOT)

    assert main(["check"]) == 0

    assert "1 rule(s): 0 violated" in capsys.readouterr().out
