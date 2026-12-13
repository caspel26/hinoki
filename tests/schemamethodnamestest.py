"""Schema fields named like a ``Schema`` method."""

import copy
import dataclasses
import json
import pickle
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
from openapi_spec_validator import validate

from hinoki import Field, Hinoki, Schema, crud, http
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError, ValidationError
from hinoki.http import Query
from hinoki.orm import Model, field, pk
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import derive
from hinoki.schema.methodnames import (
    CLASS_METHODS,
    INSTANCE_METHODS,
    PRIVATE_METHODS,
)
from hinoki.testing import ASGIClient
from tests.kisoservertest import JSON, fetch
from tests.mcpapptest import call, reader, rpc, tool


# mypy reports an override of a base method; the runtime keeps both meanings
class Clash(Schema):
    fields: list[str] = Field(default_factory=list)  # type: ignore[assignment]
    specs: str = "x"  # type: ignore[assignment]
    validate: int = 3  # type: ignore[assignment]
    from_model: str  # type: ignore[assignment]
    validate_json: str = Field(description="a note")  # type: ignore[assignment]
    computed_fields: Annotated[str, Field(max_length=4)] = "ok"  # type: ignore[assignment]


class Child(Clash):
    other: str = "o"


class Doc(Model, table="method_name_docs"):
    id: UUID = pk(default_factory=uuid4)
    fields: str = field(max_length=10, default="")
    specs: str = field(max_length=10, default="s")


@derive(Doc)
class DocOut(Schema):
    pass


@derive(Doc, only=("fields", "specs"))
class DocIn(Schema):
    pass


VALUES = {"from_model": "f", "validate_json": "j"}
DEFAULTS: dict[str, Any] = {
    "fields": [],
    "specs": "x",
    "validate": 3,
    "from_model": "f",
    "validate_json": "j",
    "computed_fields": "ok",
}


def test_every_schema_method_name_is_classified() -> None:
    found = {name for name in dir(Schema) if not name.startswith("__")}
    assert found == CLASS_METHODS | set(INSTANCE_METHODS) | set(PRIVATE_METHODS)


@pytest.mark.parametrize("name", sorted(CLASS_METHODS))
def test_a_class_method_name_is_an_ordinary_required_field(name: str) -> None:
    schema = declare({"__annotations__": {name: str}})
    spec = Schema.specs.__func__(schema)[name]  # type: ignore[attr-defined]
    assert spec.required
    assert callable(getattr(schema, name))
    item = schema(**{name: "a"})
    assert getattr(item, name) == "a"
    assert item.dump() == {name: "a"} and item.dump(include=[name]) == {name: "a"}
    assert getattr(item.replace(**{name: "b"}), name) == "b"
    document = Hinoki(include=[echo(schema)]).openapi()
    validate(document)
    assert document["components"]["schemas"]["Named"]["required"] == [name]


def declare(body: dict[str, Any]) -> Any:
    """A schema named ``Named`` declared from a class body."""
    metaclass: Any = type(Schema)
    return metaclass("Named", (Schema,), {"__module__": __name__, **body})


def echo(schema: Any) -> Any:
    async def handler(data: Any) -> Any:
        return data

    handler.__annotations__ = {"data": schema, "return": schema}
    return http.post("/echo")(handler)


@pytest.mark.parametrize("schema", [Clash, Child])
def test_defaults_do_not_hide_the_methods(schema: type[Clash]) -> None:
    extra = {"other": "o"} if schema is Child else {}
    expected = {**DEFAULTS, **extra}
    item = schema(**VALUES)  # type: ignore[arg-type]
    assert item.dump() == expected == item.to_dict()
    assert item.dump(exclude_unset=True) == VALUES
    assert item.dump(exclude=["specs"]) == {
        k: v for k, v in expected.items() if k != "specs"
    }
    assert list(Schema.specs.__func__(schema)) == list(expected)  # type: ignore[attr-defined]
    assert [f.name for f in dataclasses.fields(schema)] == list(expected)
    assert copy.copy(item) == item == copy.deepcopy(item)
    assert pickle.loads(pickle.dumps(item)) == item  # noqa: S301 - own bytes
    assert item.replace(specs="y").specs == "y"


def test_the_methods_still_work() -> None:
    decoded = Child.validate_text(  # type: ignore[unreachable,unused-ignore]
        {"from_model": ["f"], "validate_json": ["j"]}
    )
    assert decoded.dump() == {**DEFAULTS, "other": "o"}
    row = SimpleNamespace(**{**DEFAULTS, "specs": "row", "other": "r"})
    assert Schema.from_model.__func__(Child, row).dump()["specs"] == "row"  # type: ignore[attr-defined]
    with pytest.raises(ValidationError) as found:
        Schema.validate_text.__func__(Clash, {"computed_fields": ["toolong"]})  # type: ignore[attr-defined]
    assert {(d.path, d.code) for d in found.value.details} >= {
        ("from_model", "required"),
        ("computed_fields", "max_length"),
    }


@pytest.mark.parametrize("name", [*INSTANCE_METHODS, *PRIVATE_METHODS])
def test_a_name_that_cannot_work_is_refused_with_the_alias_to_write(
    name: str,
) -> None:
    with pytest.raises(RegistrationError) as found:
        declare({"__annotations__": {name: str}})
    assert f"field name conflicts with the Schema.{name}() method" in str(found.value)
    assert f'Field(alias="{name}")' in str(found.value)


@pytest.mark.parametrize(
    ("default", "refused"),
    [(dataclasses.field(default="a"), False), (Field(max_length=1), True)],
)
def test_the_default_of_such_a_field_follows_the_usual_rules(
    default: object, refused: bool
) -> None:
    body = {"__annotations__": {"specs": str}, "specs": default}
    if refused:
        with pytest.raises(RegistrationError, match="belong in"):
            declare(body)
    else:
        assert declare(body)().specs == "a"


@http.post("/names/body")
async def body_echo(data: Clash) -> Clash:
    return data


@http.get("/names/query")
async def query_echo(filters: Query[Clash]) -> Clash:
    return filters


async def test_requests_read_and_write_the_fields_on_both_servers() -> None:
    app = Hinoki(include=[body_echo, query_echo])
    body = json.dumps({**VALUES, "fields": ["a"]}).encode()
    expected = {**DEFAULTS, "fields": ["a"]}
    query = "from_model=f&validate_json=j&fields=a"
    async with ASGIClient(app) as client:
        posted = await client.post(
            "/names/body", body=body, headers={"content-type": "application/json"}
        )
        queried = await client.get("/names/query", query=query)
    assert posted.body == expected == queried.body
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        length = f"content-length: {len(body)}\r\n"
        native = await fetch(port, "POST", "/names/body", JSON + length, body=body)
        asked = await fetch(port, "GET", f"/names/query?{query}")
    finally:
        await worker.stop()
    assert native.json() == expected == asked.json()


async def test_generated_crud_and_its_mcp_tool_read_model_columns(
    tmp_path: Path,
) -> None:
    url = f"sqlite:///{tmp_path / 'names.sqlite3'}"
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        await database.aexecute(
            create_table_sql("method_name_docs", table_state(Doc), "sqlite")
        )
    finally:
        database.close()
    declared = crud(
        Doc, path="/docs-by-name", read=DocOut, create=DocIn, public_writes=True
    )
    api = declared.api()
    app = Hinoki(include=[api], modules=[DatabaseModule(url)])
    app.include(*expose_as_mcp(app, tools=["*.list"], access=reader))
    validate(app.openapi())
    async with ASGIClient(app) as client:
        made = await client.post("/docs-by-name", json={"fields": "a"})
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        found = await tool(client, listed[0]["name"])
    assert made.status == 201, made.body
    assert made.body == {"id": made.body["id"], "fields": "a", "specs": "s"}
    assert found["structuredContent"]["items"] == [made.body]
