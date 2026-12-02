"""``hinoki import openapi``: generation, re-runs, hostile input and --verify."""

from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hinoki import jsontext
from hinoki.__main__ import main, parser
from hinoki.cli.help import command_help
from hinoki.openapiimport import typeexpr
from hinoki.openapiimport import verify as verification
from hinoki.openapiimport.spec import (
    MAX_DEPTH,
    MAX_OPERATIONS,
    MAX_SPEC_BYTES,
    SpecError,
    load,
)
from hinoki.openapiimport.writer import MANIFEST, read_manifest

Json = dict[str, Any]


def ref(name: str) -> Json:
    return {"$ref": f"#/components/schemas/{name}"}


def response(description: str, schema: Json | None = None) -> Json:
    found: Json = {"description": description}
    if schema is not None:
        found["content"] = {"application/json": {"schema": schema}}
    return found


def query_param(name: str, schema: Json, required: bool = False) -> Json:
    return {"name": name, "in": "query", "required": required, "schema": schema}


def path_param(name: str, schema: Json) -> Json:
    return {"name": name, "in": "path", "required": True, "schema": schema}


def json_body(schema: Json) -> Json:
    return {"required": True, "content": {"application/json": {"schema": schema}}}


class Paths:
    """A tiny builder for the paths of the synthetic document."""

    def __init__(self) -> None:
        self.items: Json = {}

    def add(  # noqa: PLR0913 - a test helper mirrors the keys of an operation
        self,
        path: str,
        method: str,
        operation_id: str,
        tag: str | None,
        *,
        params: tuple[Json, ...] = (),
        body: Json | None = None,
        ok: Json | None = None,
        status: str = "200",
        security: list[Json] | None = None,
        errors: tuple[str, ...] = ("404",),
    ) -> None:
        node: Json = {
            "operationId": operation_id,
            "tags": [tag] if tag else [],
            "summary": f"{operation_id} summary",
            "parameters": list(params),
            "responses": {status: response("ok", ok)},
        }
        for code in errors:
            node["responses"][code] = response("error " + code, ref("Error"))
        if body is not None:
            node["requestBody"] = body
        if security is not None:
            node["security"] = security
        self.items.setdefault(path, {})[method] = node


UUID_ID = {"type": "string", "format": "uuid"}
INT_ID = {"type": "integer"}


def identity_paths(p: Paths) -> None:
    kind = query_param("kind", ref("Kind"))
    page = query_param("page", {"type": "integer", "minimum": 1})
    text = query_param("q", {"type": "string", "maxLength": 50})
    idp = (path_param("idp-id", UUID_ID),)
    note = {"type": "string", "nullable": True, "maxLength": 20}
    patch = {"allOf": [ref("IdpIn"), {"type": "object", "properties": {"note": note}}]}
    p.add("/idps", "get", "list_idps", "identity", params=(page, kind, text),
          ok={"type": "array", "items": ref("Idp")}, errors=("400",))  # fmt: skip
    p.add("/idps", "post", "create_idp", "identity", body=json_body(ref("IdpIn")),
          ok=ref("Idp"), status="201", errors=("400", "409"))  # fmt: skip
    p.add("/idps/{idp-id}", "get", "get_idp", "identity", params=idp, ok=ref("Idp"))
    p.add("/idps/{idp-id}", "put", "replace_idp", "identity", params=idp,
          body=json_body(ref("IdpIn")), ok=ref("Idp"))  # fmt: skip
    p.add("/idps/{idp-id}", "patch", "patch_idp", "identity", params=idp,
          body=json_body(patch), ok=ref("Idp"))  # fmt: skip
    p.add("/idps/{idp-id}", "delete", "delete_idp", "identity", params=idp,
          status="204")  # fmt: skip


def user_paths(p: Paths) -> None:
    limit = {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
    tenant = {"name": "x-tenant", "in": "header", "schema": {"type": "string"}}
    user = (path_param("user_id", INT_ID),)
    upload = {
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": {"type": "string", "format": "binary"},
                        "title": {"type": "string", "maxLength": 40},
                    },
                }
            }
        }
    }
    p.add("/users", "get", "list_users", "users",
          params=(query_param("limit", limit), tenant),
          ok={"type": "array", "items": ref("User")},
          security=[{"apiKey": []}])  # fmt: skip
    p.add("/users", "post", "create_user", "users", body=json_body(ref("UserIn")),
          ok=ref("User"), status="201", errors=("400", "403"),
          security=[{"bearer": ["users:write"]}, {"apiKey": []}])  # fmt: skip
    p.add("/users/{user_id}", "get", "get_user", "users", params=user,
          ok=ref("User"), security=[])  # fmt: skip
    p.add("/users/{user_id}", "delete", "delete_user", "users", params=user,
          status="204")  # fmt: skip
    p.add("/users/{user_id}/avatar", "post", "upload_avatar", "users", params=user,
          body=upload, ok=ref("User"), status="201")  # fmt: skip


def shop_paths(p: Paths) -> None:
    pets = {"type": "array", "items": ref("Pet")}
    pet = (path_param("pet_id", {"type": "string"}),)
    order = (path_param("order_id", INT_ID),)
    status = query_param("status", {"type": "string", "enum": ["open", "paid"]})
    since = query_param("since", {"type": "string", "format": "date-time"})
    form = {
        "required": True,
        "content": {"application/x-www-form-urlencoded": {"schema": ref("OrderForm")}},
    }
    p.add("/pets", "get", "list_pets", "pets", ok=pets)
    p.add("/pets", "post", "create_pet", "pets", body=json_body(ref("Pet")),
          ok=ref("Pet"), status="201", errors=("400",))  # fmt: skip
    p.add("/pets/{pet_id}", "get", "get_pet", "pets", params=pet, ok=ref("Pet"))
    p.add("/pets/{pet_id}", "delete", "delete_pet", "pets", params=pet, status="204")
    p.add("/orders", "get", "list_orders", "orders", params=(status, since),
          ok={"type": "array", "items": ref("Order")})  # fmt: skip
    p.add("/orders", "post", "create_order", "orders", body=form, ok=ref("Order"),
          status="201")  # fmt: skip
    p.add("/orders/{order_id}", "get", "get_order", "orders", params=order,
          ok=ref("Order"))  # fmt: skip
    p.add("/orders/{order_id}/lines", "get", "list_lines", "orders", params=order,
          ok={"type": "array", "items": ref("Line")})  # fmt: skip
    p.add("/orders/{order_id}/lines", "post", "add_line", "orders", params=order,
          body=json_body(ref("Line")), ok=ref("Line"), status="201")  # fmt: skip


def misc_paths(p: Paths) -> None:
    cookie = {"name": "session", "in": "cookie", "schema": {"type": "string"}}
    rows = {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["label"],
            "properties": {"label": {"type": "string"}, "n": {"type": "integer"}},
        },
    }
    report = {
        "type": "object",
        "required": ["total"],
        "properties": {"total": {"type": "number"}, "rows": rows},
    }
    health = {
        "type": "object",
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}},
    }
    search = {
        "type": "object",
        "required": ["text"],
        "properties": {"text": {"type": "string", "maxLength": 100}},
    }
    mixed = {
        "oneOf": [ref("Cat"), ref("Dog")],
        "discriminator": {"propertyName": "kind"},
    }
    day = (path_param("day", {"type": "string", "format": "date"}), cookie)
    p.add("/reports/{day}", "get", "get_report", "reports", params=day, ok=report)
    p.add("/health", "get", "health", None, ok=health, security=[], errors=())
    p.add("/tree", "get", "get_tree", "misc", ok=ref("Node"), errors=())
    p.add("/search", "query", "search", "misc", body=json_body(search),
          ok={"type": "array", "items": ref("Pet")}, errors=())  # fmt: skip
    p.add("/mixed", "get", "get_mixed", "misc", ok=mixed, errors=())
    p.add("/legacy", "head", "head_legacy", "misc", errors=())


def string(**extra: Any) -> Json:
    return {"type": "string", **extra}


def obj(properties: Json, *required: str) -> Json:
    return {"type": "object", "required": list(required), "properties": properties}


def components() -> Json:
    return {
        "Error": obj(
            {
                "code": string(
                    enum=["bad_request", "not_found", "conflict", "forbidden"]
                ),
                "message": string(maxLength=200),
            },
            "code",
            "message",
        ),
        "Kind": string(enum=["oidc", "saml"]),
        "Idp": obj(
            {
                "id": UUID_ID,
                "class": string(maxLength=64),
                "display_name": string(nullable=True, maxLength=80),
                "kind": ref("Kind"),
                "settings": {"type": "object", "additionalProperties": string()},
            },
            "id",
            "class",
            "kind",
        ),
        "IdpIn": obj(
            {
                "class": string(maxLength=64),
                "kind": ref("Kind"),
                "datetime": {"type": ["string", "null"], "maxLength": 30},
            },
            "class",
            "kind",
        ),
        "User": {
            "allOf": [
                ref("UserIn"),
                obj(
                    {
                        "id": INT_ID,
                        "tags": {"type": "array", "items": string(maxLength=20)},
                    },
                    "id",
                ),
            ]
        },
        "UserIn": obj(
            {
                "email": string(format="email", maxLength=120),
                "age": {"type": "integer", "minimum": 0, "maximum": 150},
                "score": {"type": "number", "exclusiveMinimum": 0},
            },
            "email",
        ),
        "Pet": {
            "oneOf": [ref("Cat"), ref("Dog")],
            "discriminator": {"propertyName": "kind"},
        },
        "Cat": obj({"kind": string(enum=["cat"]), "lives": INT_ID}, "kind"),
        "Dog": obj(
            {"kind": string(enum=["dog"]), "bark": string(maxLength=10)}, "kind"
        ),
        "Order": obj(
            {
                "id": INT_ID,
                "status": string(enum=["open", "paid"]),
                "lines": {"type": "array", "items": ref("Line")},
            },
            "id",
            "status",
        ),
        "OrderForm": obj({"customer": string(maxLength=50), "qty": INT_ID}, "customer"),
        "Line": obj(
            {"sku": string(maxLength=40), "qty": {"type": "integer", "default": 1}},
            "sku",
        ),
        "Node": obj(
            {
                "name": string(maxLength=20),
                "children": {"type": "array", "items": ref("Node")},
            }
        ),
    }


def synthetic_spec() -> Json:
    paths = Paths()
    for build in (identity_paths, user_paths, shop_paths, misc_paths):
        build(paths)
    schemes = {
        "bearer": {"type": "http", "scheme": "bearer"},
        "apiKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"},
    }
    return {
        "openapi": "3.0.3",
        "info": {"title": "synthetic", "version": "1"},
        "security": [{"bearer": []}],
        "paths": paths.items,
        "components": {"schemas": components(), "securitySchemes": schemes},
    }


def write_spec(path: Path, spec: dict[str, Any]) -> Path:
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def generate(spec: Path, output: Path, *flags: str) -> int:
    return main(["import", "openapi", str(spec), "--output", str(output), *flags])


def tree(output: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(output)): p.read_bytes()
        for p in sorted(output.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts
    }


@pytest.fixture(scope="module")
def built(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, dict[str, Any]]:
    root = tmp_path_factory.mktemp("acceptance")
    spec = write_spec(root / "spec.json", synthetic_spec())
    output = root / "legacy_api"
    assert generate(spec, output, "--verify") == 0
    return spec, output, read_manifest(output)


# (a) acceptance ------------------------------------------------------------


def test_acceptance_generates_a_package_that_verifies(
    built: tuple[Path, Path, dict[str, Any]],
) -> None:
    _, output, manifest = built
    assert len(manifest["operations"]) == 26
    assert manifest["operations"]["GET /idps/{idp-id}"]["renames"] == {
        "idp-id": "idp_id"
    }
    assert manifest["operations"]["GET /users"]["not_bound"] == ["header:x-tenant"]
    assert manifest["operations"]["GET /reports/{day}"]["not_bound"] == [
        "cookie:session"
    ]
    assert manifest["operations"]["HEAD /legacy"]["skipped"]
    assert any("date path parameter" in t for t in manifest["todos"])
    assert {p.name for p in (output / "api").glob("*.py")} >= {
        "identity.py",
        "users.py",
    }


def test_acceptance_package_imports_under_isolated_python(
    built: tuple[Path, Path, dict[str, Any]], tmp_path: Path
) -> None:
    _, output, _ = built
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "import legacy_api.routes as r; print(len(r.routes))"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(output.parent)],
        capture_output=True,
        cwd=tmp_path,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    assert int(done.stdout) == 7


def test_generated_text_shows_the_translated_schemas(
    built: tuple[Path, Path, dict[str, Any]],
) -> None:
    _, output, _ = built
    schemas = (output / "schemas.py").read_text()
    assert 'Kind = Literal["oidc", "saml"]' in schemas
    assert (
        "display_name: Annotated[str, Field(max_length=80)] | None | Unset = UNSET"
        in schemas
    )
    assert 'Pet = Annotated[Cat | Dog, Field(discriminator="kind")]' in schemas
    assert "class User(UserIn):" in schemas
    assert 'class_: Annotated[str, Field(max_length=64, alias="class")]' in schemas
    assert "qty: int = 1" in schemas
    assert "TODO(schema)" not in schemas
    assert "children: list[str]" in schemas  # the recursive reference is cut
    manifest = jsontext.loads((output / MANIFEST).read_bytes())
    assert any("recursive $ref" in t for t in manifest["todos"])


def test_generated_security_fails_closed_and_public_is_explicit(
    built: tuple[Path, Path, dict[str, Any]],
) -> None:
    _, output, _ = built
    security = (output / "security.py").read_text()
    assert "raise NotImplementedError" in security
    assert "AnyOf(Bearer(), ApiKey())" in security
    assert 'USERS_WRITE = "users:write"' in security
    users = (output / "api" / "users.py").read_text()
    assert 'access=Public("declared public by the imported OpenAPI document")' in users
    assert "atomic=True" in users
    handler = (output / "api" / "identity.py").read_text()
    assert 'raise NotImplementedError("get_idp")' in handler
    assert "TODO(rename): path parameter 'idp-id' -> 'idp_id'" in handler


def test_error_body_becomes_the_error_contract(
    built: tuple[Path, Path, dict[str, Any]],
) -> None:
    _, output, _ = built
    errors = (output / "errors.py").read_text()
    assert 'contract = ErrorContract(body=schemas.Error, code_field="code")' in errors
    assert 'Http404 = define("Http404"' in errors
    assert "TODO(code)" in errors


def test_compare_detects_a_regenerated_document_that_differs(
    built: tuple[Path, Path, dict[str, Any]],
) -> None:
    spec_path, output, manifest = built
    spec = load(spec_path)
    result, why = verification.run_isolated(output.parent, "legacy_api")
    assert result is not None, why
    document = result["openapi"]
    assert verification.compare(spec, document, manifest) == []
    broken = copy.deepcopy(document)
    del broken["paths"]["/pets"]["get"]
    broken["paths"]["/users"]["get"]["parameters"] = []
    del broken["paths"]["/orders"]["post"]["responses"]["201"]
    problems = verification.compare(spec, broken, manifest)
    assert any("GET /pets" in p for p in problems)
    assert any("query parameters" in p for p in problems)
    assert any("statuses" in p for p in problems)


def test_fixed_point_import_of_the_regenerated_document(
    built: tuple[Path, Path, dict[str, Any]], tmp_path: Path
) -> None:
    _, output, manifest = built
    result, _ = verification.run_isolated(output.parent, "legacy_api")
    assert result is not None
    again = write_spec(tmp_path / "again.json", result["openapi"])
    second = tmp_path / "second_api"
    assert generate(again, second) == 0
    other = read_manifest(second)
    first_ops = {
        (op["path"].replace("{idp_id}", "{}"), key.split()[0])
        for key, op in manifest["operations"].items()
        if not op["skipped"]
    }
    second_ops = {
        (op["path"].replace("{idp_id}", "{}"), key.split()[0])
        for key, op in other["operations"].items()
    }
    assert {(p.split("{")[0], m) for p, m in first_ops} == {
        (p.split("{")[0], m) for p, m in second_ops
    }
    for key, op in other["operations"].items():
        assert op["not_bound"] == []
        assert op["renames"] == {}, key


# (b) idempotence -----------------------------------------------------------


def test_second_run_is_byte_identical_and_check_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    output = tmp_path / "pkg_one"
    assert generate(spec, output) == 0
    first = tree(output)
    assert generate(spec, output) == 0
    assert tree(output) == first
    assert generate(spec, output, "--check") == 0
    capsys.readouterr()
    other = tmp_path / "pkg_two"
    assert generate(spec, other, "--check") == 1
    assert not other.exists()


def test_generation_is_deterministic_across_directories(tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    assert generate(spec, tmp_path / "same_a") == 0
    assert generate(spec, tmp_path / "same_b") == 0
    first, second = tree(tmp_path / "same_a"), tree(tmp_path / "same_b")
    assert first.keys() == second.keys()
    for name in first.keys() - {MANIFEST}:
        assert first[name].replace(b"same_a", b"same_b") == second[name], name
    drop = ("files", "package")
    one, two = (json.loads(t[MANIFEST]) for t in (first, second))
    assert {k: v for k, v in one.items() if k not in drop} == {
        k: v for k, v in two.items() if k not in drop
    }


# (c) re-run ----------------------------------------------------------------


def test_rerun_keeps_edited_handlers_and_appends_new_operations(
    tmp_path: Path,
) -> None:
    document = synthetic_spec()
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "rerun_api"
    assert generate(spec, output) == 0
    handler = output / "api" / "pets.py"
    edited = handler.read_text().replace(
        'raise NotImplementedError("get_pet")', "return None  # mine"
    )
    handler.write_text(edited)
    document["paths"]["/pets/{pet_id}/toys"] = {
        "get": {
            "operationId": "list_toys",
            "tags": ["pets"],
            "responses": {"200": {"description": "ok"}},
        }
    }
    write_spec(spec, document)
    assert generate(spec, output) == 0
    after = handler.read_text()
    assert after.startswith(edited)
    assert "return None  # mine" in after
    assert after.count("async def list_toys") == 1
    assert "# --- added by hinoki import openapi" in after
    ast.parse(after)
    assert generate(spec, output) == 0
    assert handler.read_text() == after


def test_rerun_never_overwrites_an_edited_generated_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = synthetic_spec()
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "edited_api"
    assert generate(spec, output) == 0
    schemas = output / "schemas.py"
    mine = schemas.read_text() + "\n# my edit\n"
    schemas.write_text(mine)
    document["components"]["schemas"]["Cat"]["properties"]["tail"] = {"type": "integer"}
    write_spec(spec, document)
    capsys.readouterr()
    assert generate(spec, output) == 1
    assert schemas.read_text() == mine
    assert "tail" in (output / "schemas.py.new").read_text()
    assert "schemas.py was edited" in capsys.readouterr().err
    assert generate(spec, output) == 1  # still a conflict, still nothing lost
    assert schemas.read_text() == mine


def test_rerun_keeps_names_when_a_new_component_collides(tmp_path: Path) -> None:
    document = synthetic_spec()
    document["components"]["schemas"]["Item2"] = {
        "type": "object",
        "properties": {"a": {"type": "string", "maxLength": 3}},
    }
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "names_api"
    assert generate(spec, output) == 0
    before = read_manifest(output)["names"]["class"]
    assert before["component:Item2"] == "Item2"
    document["components"]["schemas"]["item-2"] = {
        "type": "object",
        "properties": {"b": {"type": "string", "maxLength": 3}},
    }
    write_spec(spec, document)
    assert generate(spec, output) == 0
    after = read_manifest(output)["names"]["class"]
    assert after["component:Item2"] == "Item2"
    assert after["component:item-2"] == "Item22"
    schemas = (output / "schemas.py").read_text()
    assert "class Item22(Schema):\n    b:" in schemas


def test_unparseable_handler_file_stops_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    document = synthetic_spec()
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "broken_api"
    assert generate(spec, output) == 0
    (output / "api" / "pets.py").write_text("def broken(:\n")
    document["info"]["version"] = "2"
    document["paths"]["/pets"]["get"]["operationId"] = "list_pets_again"
    write_spec(spec, document)
    before = tree(output)
    assert generate(spec, output) == 1
    assert tree(output) == before
    assert "does not parse" in capsys.readouterr().err


# (d) hostile input ---------------------------------------------------------

HOSTILE_NAMES = [
    "__import__('os').system('x')",
    "quote\"s' and \\ back",
    "line\nbreak\r\nand\x00nul",
    "bidi\u202eover\u2066ride",
    "\U0001f600 emoji \U0001f4a9",
    "../../x",
    "class",
    "__init__",
    "print",
    "os",
    "名前",
    "a" * 10_000,
    '"); import os; ("',
    "",
]


def pointer(name: str) -> str:
    return "#/components/schemas/" + name.replace("~", "~0").replace("/", "~1")


def hostile_spec() -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for index, name in enumerate(HOSTILE_NAMES):
        paths[f"/h{index}/{{p-{index}}}"] = {
            "get": {
                "operationId": name or None,
                "tags": [name] if name else [],
                "summary": name,
                "description": 'doc """ # noqa \x0c ' + name,
                "parameters": [
                    {
                        "name": f"p-{index}",
                        "in": "path",
                        "required": True,
                        "schema": {"type": "string"},
                    },
                    {
                        "name": name or "empty",
                        "in": "query",
                        "schema": {"type": "string", "enum": [name or "e", "x"]},
                    },
                ],
                "responses": {
                    "200": {
                        "description": name,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": pointer(name or "Empty")}
                            }
                        },
                    },
                    "404": {"description": name},
                },
            }
        }
    schemas: dict[str, Any] = {
        (name or "Empty"): {
            "type": "object",
            "properties": {
                name or "x": {"type": "string", "default": name},
                "self": {"$ref": pointer(name or "Empty")},
                "class": {"type": "string"},
                "a.b": {"type": "string"},
                "datetime": {"type": "string"},
                "validate": {"type": "string"},
            },
        }
        for name in HOSTILE_NAMES
    }
    return {
        "openapi": "3.1.0",
        "info": {"title": "x", "version": "1"},
        "paths": paths,
        "components": {
            "schemas": schemas,
            "securitySchemes": {name: {"type": "oauth2"} for name in HOSTILE_NAMES[:3]},
        },
    }


ALLOWED_CALLS = {
    "RouteGroup", "define", "ErrorContract", "Access", "AnyOf", "Field", "Public",
    "get", "post", "put", "patch", "delete", "query",
    "Bearer", "ApiKey", "NotImplementedError",
}  # fmt: skip


def check_inert_body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
    """A generated handler holds a docstring, comments and one raise, nothing else."""
    for stmt in node.body:
        assert isinstance(stmt, ast.Expr | ast.Raise | ast.Pass)
        if isinstance(stmt, ast.Expr):
            assert isinstance(stmt.value, ast.Constant)
        if isinstance(stmt, ast.Raise):
            assert isinstance(stmt.exc, ast.Call)
            assert isinstance(stmt.exc.func, ast.Name)
            assert stmt.exc.func.id == "NotImplementedError"


def call_name(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "?")


def calls_outside_functions(tree: ast.Module) -> list[str]:
    found: list[str] = []
    stack: list[ast.AST] = [*tree.body]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            check_inert_body(node)
            stack.extend(node.decorator_list)
            continue
        if isinstance(node, ast.Call):
            found.append(call_name(node))
        stack.extend(ast.iter_child_nodes(node))
    return found


def test_hostile_spec_generates_inert_code_inside_the_output(
    tmp_path: Path,
) -> None:
    spec = write_spec(tmp_path / "spec.json", hostile_spec())
    marker = tmp_path / "MARKER"
    output = tmp_path / "hostile_api"
    assert generate(spec, output) == 0
    assert not marker.exists()
    files = list(output.rglob("*.py"))
    assert files
    for path in files:
        resolved = path.resolve()
        assert resolved.is_relative_to(output.resolve())
        tree_ = ast.parse(path.read_text(encoding="utf-8"))
        assert set(calls_outside_functions(tree_)) <= ALLOWED_CALLS, path
    assert all(
        p.resolve().is_relative_to(tmp_path.resolve()) for p in tmp_path.rglob("*")
    )
    assert not (tmp_path.parent / "x").exists()
    names = {p.stem for p in (output / "api").glob("*.py")}
    assert all(n.isidentifier() and n.isascii() for n in names)
    assert len({n.lower() for n in names}) == len(names)
    for text in ("\u202e", "\u2066", "\x00"):
        assert all(text not in p.read_text(encoding="utf-8") for p in files)


def test_hostile_spec_package_imports_and_verifies(tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec.json", hostile_spec())
    output = tmp_path / "hostile_two"
    assert generate(spec, output) == 0
    result, why = verification.run_isolated(output.parent, "hostile_two")
    assert result is not None, why
    manifest = read_manifest(output)
    assert manifest["operations"]
    ids = {
        o["operationId"]
        for item in result["openapi"]["paths"].values()
        for o in item.values()
        if "operationId" in o
    }
    assert "__import__('os').system('x')" in ids
    assert "\U0001f600 emoji \U0001f4a9" in ids


def test_generator_never_executes_spec_content(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    payload = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    document = synthetic_spec()
    document["paths"]["/evil"] = {
        "get": {
            "operationId": payload,
            "summary": payload,
            "tags": [payload],
            "responses": {"200": {"description": payload}},
        }
    }
    document["components"]["schemas"][payload] = {
        "type": "object",
        "properties": {
            payload: {"type": "string", "default": payload, "pattern": payload}
        },
    }
    spec = write_spec(tmp_path / "spec.json", document)
    assert generate(spec, tmp_path / "evil_api") == 0
    assert not marker.exists()
    result, why = verification.run_isolated(tmp_path, "evil_api")
    assert result is not None, why
    assert not marker.exists()


def test_symlinks_and_bad_outputs_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    outside = tmp_path / "outside"
    outside.mkdir()
    output = tmp_path / "link_api"
    assert generate(spec, output) == 0
    (output / "api" / "extra.py").symlink_to(outside / "target.py")
    before = tree(output)
    assert generate(spec, output) == 2
    assert not (outside / "target.py").exists()
    assert tree(output) == before
    linked = tmp_path / "linked_dir"
    linked.symlink_to(outside, target_is_directory=True)
    assert generate(spec, linked) == 2
    afile = tmp_path / "afile"
    afile.write_text("x")
    assert generate(spec, afile) == 2
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "mine.txt").write_text("keep")
    assert generate(spec, busy) == 2
    assert (busy / "mine.txt").read_text() == "keep"
    assert "symlink" in capsys.readouterr().err


def test_tampered_manifest_cannot_inject_names(tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    output = tmp_path / "tamper_api"
    assert generate(spec, output) == 0
    manifest = json.loads((output / MANIFEST).read_text())
    manifest["names"]["class"]["component:Cat"] = "Cat(): import os"
    (output / MANIFEST).write_text(json.dumps(manifest))
    assert generate(spec, output) == 2


@pytest.mark.parametrize(
    ("scope", "original", "name", "reason"),
    [
        ("class", "component:Cat", "Dog", "records the name 'Dog' twice"),
        ("class", "component:Cat", "Schema", "reserved name 'Schema'"),
        ("provider", "bearer", "BearerAuth", "reserved name 'BearerAuth'"),
        ("module", "<untagged>", "schemas", "reserved name 'schemas'"),
    ],
)
def test_tampered_manifest_cannot_collide_names(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scope: str,
    original: str,
    name: str,
    reason: str,
) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    output = tmp_path / "collide_api"
    assert generate(spec, output) == 0
    manifest = json.loads((output / MANIFEST).read_text())
    assert original in manifest["names"][scope]
    manifest["names"][scope][original] = name
    (output / MANIFEST).write_text(json.dumps(manifest))
    before = tree(output)
    capsys.readouterr()
    assert generate(spec, output) == 2
    assert reason in capsys.readouterr().err
    assert tree(output) == before


# (e) limits ----------------------------------------------------------------


def minimal(**extra: Any) -> dict[str, Any]:
    return {
        "openapi": "3.0.0",
        "info": {"title": "x", "version": "1"},
        "paths": {},
        **extra,
    }


def test_limits_name_their_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    many = {
        f"/p{i}": {
            "get": {"operationId": f"o{i}", "responses": {"200": {"description": "ok"}}}
        }
        for i in range(MAX_OPERATIONS + 1)
    }
    cases = {
        "operations": write_spec(tmp_path / "ops.json", minimal(paths=many)),
        "nesting": tmp_path / "deep.json",
        "bytes": tmp_path / "big.json",
        "yaml": tmp_path / "spec.yaml",
        "missing": tmp_path / "missing.json",
        "version": write_spec(tmp_path / "v.json", {"openapi": "2.0", "paths": {}}),
        "pointer": write_spec(
            tmp_path / "ptr.json",
            minimal(
                paths={
                    "/a": {
                        "get": {
                            "responses": {
                                "200": {
                                    "description": "x",
                                    "content": {
                                        "application/json": {
                                            "schema": {
                                                "$ref": "#/components/schemas/Nope"
                                            }
                                        }
                                    },
                                }
                            }
                        }
                    }
                }
            ),
        ),
        "properties": write_spec(
            tmp_path / "props.json",
            minimal(
                components={
                    "schemas": {"A": {"properties": {f"p{i}": {} for i in range(501)}}}
                }
            ),
        ),
    }
    cases["digits"] = write_spec(
        tmp_path / "digits.json",
        minimal(
            paths={
                "/a": {
                    "get": {
                        "responses": {"200": {"$ref": "#/paths/~1a/get/tags/\u00b2"}}
                    }
                }
            }
        ),
    )
    twice = {
        "get": {"operationId": "same", "responses": {"200": {"description": "ok"}}}
    }
    cases["duplicate"] = write_spec(
        tmp_path / "dup.json", minimal(paths={"/a": twice, "/b": twice})
    )
    cases["nesting"].write_text(
        '{"openapi":"3.0.0","x":' + "[" * (MAX_DEPTH + 1) + "]" * (MAX_DEPTH + 1) + "}"
    )
    cases["bytes"].write_bytes(b" " * (MAX_SPEC_BYTES + 1))
    cases["yaml"].write_text("openapi: 3.0.0\n")
    expected = {
        "operations": "too many operations",
        "nesting": "nesting deeper",
        "bytes": "larger than",
        "yaml": "JSON only",
        "missing": "cannot read",
        "version": "openapi version",
        "pointer": "missing node: #/components/schemas/Nope",
        "properties": "more than 500 properties",
        "digits": "missing node",
        "duplicate": "is used by",
    }
    for name, path in cases.items():
        capsys.readouterr()
        assert generate(path, tmp_path / f"out_{name}") == 2, name
        assert expected[name] in capsys.readouterr().err, name
        assert not (tmp_path / f"out_{name}").exists()


def test_external_refs_become_todos_and_nothing_is_fetched(tmp_path: Path) -> None:
    document = synthetic_spec()
    document["paths"]["/ext"] = {
        "get": {
            "operationId": "ext",
            "responses": {
                "200": {
                    "description": "ok",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "http://127.0.0.1:1/x.json#/A"}
                        }
                    },
                }
            },
        }
    }
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "ext_api"
    assert generate(spec, output) == 0
    todos = read_manifest(output)["todos"]
    assert any("external $ref" in t for t in todos)


def test_same_route_twice_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    both = {"get": {"operationId": "a", "responses": {"200": {"description": "ok"}}}}
    spec = write_spec(
        tmp_path / "s.json",
        minimal(
            paths={
                "/a/{x}": both,
                "/a/{y}": {
                    "get": {
                        "operationId": "b",
                        "responses": {"200": {"description": "ok"}},
                    }
                },
            }
        ),
    )
    assert generate(spec, tmp_path / "same_route") == 2
    assert "same route" in capsys.readouterr().err


def test_load_refuses_without_reading_a_huge_document(tmp_path: Path) -> None:
    path = tmp_path / "huge.json"
    path.write_bytes(b"x" * (MAX_SPEC_BYTES + 1))
    with pytest.raises(SpecError, match="larger"):
        load(path)


# (f) other cases -----------------------------------------------------------


def test_non_bmp_operation_id_survives_into_the_regenerated_document(
    tmp_path: Path,
) -> None:
    document = minimal(
        paths={
            "/e": {
                "get": {
                    "operationId": "get_\U0001f600",
                    "responses": {"200": {"description": "ok"}},
                }
            }
        }
    )
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "emoji_api"
    assert generate(spec, output, "--verify") == 0
    result, _ = verification.run_isolated(output.parent, "emoji_api")
    assert result is not None
    assert result["openapi"]["paths"]["/e"]["get"]["operationId"] == "get_\U0001f600"


def test_openapi_31_nullable_types_and_unsupported_keywords(tmp_path: Path) -> None:
    document = minimal(
        paths={
            "/n": {
                "get": {
                    "operationId": "n",
                    "responses": {
                        "200": {
                            "description": "ok",
                            "content": {
                                "application/json": {
                                    "schema": {"$ref": "#/components/schemas/N"}
                                }
                            },
                        }
                    },
                }
            }
        },
        components={
            "schemas": {
                "N": {
                    "type": "object",
                    "required": ["a"],
                    "properties": {
                        "a": {"type": ["string", "null"], "maxLength": 5},
                        "b": {"type": "string", "pattern": "(?=x)"},
                        "c": {
                            "type": "object",
                            "patternProperties": {"x": {}},
                            "additionalProperties": {"type": "integer"},
                        },
                        "d": {"const": "fixed"},
                        "e": {"type": "integer", "exclusiveMinimum": 3},
                        "f": {
                            "type": "string",
                            "format": "email",
                            "pattern": "^.+@.+$",
                        },
                    },
                }
            }
        },
    )
    document["openapi"] = "3.1.0"
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "nullable_api"
    assert generate(spec, output, "--verify") == 0
    text = (output / "schemas.py").read_text()
    assert "a: Annotated[str, Field(max_length=5)] | None" in text
    assert 'd: Literal["fixed"] | Unset = UNSET' in text
    assert "e: Annotated[int, Field(gt=3)] | Unset = UNSET" in text
    assert 'f: Annotated[str, Field(pattern="^.+@.+$")] | Unset = UNSET' in text
    assert "(?=x)" not in text
    todos = read_manifest(output)["todos"]
    assert any("patternProperties" in t for t in todos)
    assert any("Rust regex" in t for t in todos)


def test_preview_prints_every_file_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    assert main(["import", "openapi", str(spec)]) == 0
    printed = capsys.readouterr().out
    assert "# ---- schemas.py ----" in printed
    assert "class Idp(Schema):" in printed
    assert main(["import", "openapi", str(spec), "--verify"]) == 2
    assert not list(tmp_path.glob("*_api"))


def test_command_is_listed_and_completed(capsys: pytest.CaptureFixture[str]) -> None:
    assert "import" in command_help(parser())
    assert main(["completion", "bash"]) == 0
    assert "/import/openapi" in capsys.readouterr().out


def test_rerun_with_unchanged_spec_keeps_every_edit_and_writes_new_files(
    tmp_path: Path,
) -> None:
    """Acceptance (c): a hand-owned handler is never touched; an edited
    generator-owned file gets ``<file>.new`` and the run exits 1."""
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    output = tmp_path / "keep_api"
    assert generate(spec, output) == 0
    handler, schemas = output / "api" / "pets.py", output / "schemas.py"
    handler.write_text(handler.read_text() + "\n# mine\n")
    schemas.write_text(schemas.read_text() + "\n# mine\n")
    handler_bytes, schemas_bytes = handler.read_bytes(), schemas.read_bytes()
    assert generate(spec, output) == 1
    assert handler.read_bytes() == handler_bytes
    assert schemas.read_bytes() == schemas_bytes
    assert (output / "schemas.py.new").is_file()
    assert not (output / "api" / "pets.py.new").exists()


def test_hinoki_check_runs_on_the_generated_package(
    built: tuple[Path, Path, dict[str, Any]], tmp_path: Path
) -> None:
    _, output, _ = built
    (tmp_path / "checkapp.py").write_text(
        "from hinoki import Hinoki\n"
        "from hinoki.rules import RequireAccess, RuleSet\n"
        "from legacy_api import errors\n"
        "from legacy_api.routes import routes\n"
        "app = Hinoki(include=routes, enforce_rules=False, "
        "error_contract=errors.contract)\n"
        "rules = RuleSet(RequireAccess())\n"
    )
    code = (
        "import sys; sys.path[:0] = sys.argv[1:3];"
        "from hinoki.__main__ import main;"
        "sys.exit(main(['check', 'checkapp:app', '--rules', 'checkapp:rules']))"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-c", code, str(output.parent), str(tmp_path)],
        capture_output=True,
        cwd=tmp_path,
        check=False,
    )
    assert done.returncode in {0, 1}, done.stderr.decode()


@pytest.mark.parametrize("keyword", ["anyOf", "allOf"])
def test_shared_reference_expansion_has_a_global_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], keyword: str
) -> None:
    document: Json = {"openapi": "3.1.0", "info": {"title": "DAG", "version": "1"}}
    nodes: Json = {"n16": {"type": "object", "properties": {"value": INT_ID}}}
    for index in reversed(range(16)):
        member = {"$ref": f"#/x-defs/n{index + 1}"}
        nodes[f"n{index}"] = {keyword: [member, member]}
    document["x-defs"] = nodes
    document["components"] = {"schemas": {"Root": {"$ref": "#/x-defs/n0"}}}
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "dag"
    assert generate(spec, output) == 2
    assert "schema expansion exceeds" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("fragment", "message"),
    [
        ({"components": None}, "components must be an object"),
        ({"components": {"schemas": None}}, "components.schemas must be an object"),
        ({"components": {"schemas": {"S": {"enum": 123}}}}, "enum must be an array"),
        ({"components": {"schemas": {"S": {"allOf": None}}}}, "allOf must be an array"),
        ({"components": {"schemas": {"S": {"oneOf": 42}}}}, "oneOf must be an array"),
        ({"components": {"schemas": {"S": {"anyOf": {}}}}}, "anyOf must be an array"),
    ],
)
def test_malformed_schema_containers_are_import_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], fragment: Json, message: str
) -> None:
    document = {
        "openapi": "3.1.0",
        "info": {"title": "Bad", "version": "1"},
        **fragment,
    }
    spec = write_spec(tmp_path / "spec.json", document)
    assert generate(spec, tmp_path / "bad") == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "bad").exists()


def test_colliding_path_names_bind_both_parameters(tmp_path: Path) -> None:
    paths = Paths()
    paths.add(
        "/items/{a-b}/{a_b}", "get", "item", "items",
        params=(path_param("a-b", INT_ID), path_param("a_b", UUID_ID)),
        errors=(),
    )  # fmt: skip
    document = {
        "openapi": "3.1.0",
        "info": {"title": "Names", "version": "1"},
        "paths": paths.items,
    }
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "names_api"
    assert generate(spec, output, "--verify") == 0
    result, why = verification.run_isolated(tmp_path, output.name)
    assert result is not None, why
    parameters = result["openapi"]["paths"]["/items/{a_b}/{a_b2}"]["get"]["parameters"]
    assert [(p["name"], p["schema"]["type"]) for p in parameters] == [
        ("a_b", "integer"),
        ("a_b2", "string"),
    ]


def test_incompatible_constraints_and_enum_defaults_generate_importable_fields(
    tmp_path: Path,
) -> None:
    properties = {
        "negative": {"type": "string", "minLength": -1, "maxLength": 5},
        "inverted": {"type": "string", "minLength": 5, "maxLength": 2},
        "zero": {"type": "integer", "multipleOf": 0},
        "floating": {"type": "number", "multipleOf": 2},
        "choice": {"type": "integer", "enum": [1, 2], "default": True},
        "step": {"type": "integer", "multipleOf": 2},
    }
    paths = Paths()
    paths.add("/items", "get", "items", "items", ok=ref("Item"), errors=())
    document = {
        "openapi": "3.1.0",
        "info": {"title": "Constraints", "version": "1"},
        "paths": paths.items,
        "components": {
            "schemas": {"Item": {"type": "object", "properties": properties}}
        },
    }
    output = tmp_path / "limits_api"
    assert generate(write_spec(tmp_path / "spec.json", document), output) == 0
    result, why = verification.run_isolated(tmp_path, output.name)
    assert result is not None, why
    emitted = result["openapi"]["components"]["schemas"]["Item"]["properties"]
    assert (
        "minLength" not in emitted["negative"] and emitted["negative"]["maxLength"] == 5
    )
    assert {"minLength", "maxLength"}.isdisjoint(emitted["inverted"])
    assert "multipleOf" not in emitted["zero"]
    assert "multipleOf" not in emitted["floating"]
    assert "default" not in emitted["choice"]
    assert emitted["step"]["multipleOf"] == 2
    todos = read_manifest(output)["todos"]
    for field in ("negative", "inverted", "zero", "floating"):
        assert any(
            todo.startswith(f"TODO(schema): components.schemas.Item.{field}:")
            for todo in todos
        )


def test_verification_subprocess_receives_no_parent_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HINOKI_TEST_PRIVATE", "synthetic-private-value")
    monkeypatch.setattr(
        verification, "SCRIPT", "import json, os; print(json.dumps(dict(os.environ)))"
    )
    result, why = verification.run_isolated(tmp_path, "unused")
    assert result is not None, why
    assert "HINOKI_TEST_PRIVATE" not in result


def test_reused_large_literal_charges_the_expansion_text_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(typeexpr, "MAX_TYPE_TEXT", 512)
    arm = {"$ref": "#/x-defs/value"}
    document = {
        "openapi": "3.1.0", "info": {"title": "Literal budget", "version": "1"},
        "x-defs": {"value": {"enum": ["x" * 150]}},
        "components": {"schemas": {"Root": {"anyOf": [arm] * 5}}},
    }  # fmt: skip
    spec = write_spec(tmp_path / "spec.json", document)
    assert generate(spec, tmp_path / "large_literal") == 2
    assert "schema expansion exceeds 512 characters" in capsys.readouterr().err


def test_verify_handles_non_scalar_path_types_and_missing_collections(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = Paths()
    paths.add(
        "/items/{key}/{slug}", "get", "item", "items",
        params=(
            path_param("key", {"type": ["integer", "null"]}),
            path_param("slug", {"type": "string", "format": []}),
        ),
        errors=(),
    )  # fmt: skip
    item = paths.items["/items/{key}/{slug}"]
    item["parameters"] = None
    item["get"]["responses"] = None
    document = {
        "openapi": "3.1.0",
        "info": {"title": "Partial spec", "version": "1"},
        "paths": paths.items,
    }
    spec = write_spec(tmp_path / "spec.json", document)
    output = tmp_path / "partial"
    assert generate(spec, output, "--verify") == 1
    assert "statuses [204] are not in the document" in capsys.readouterr().err
    result, why = verification.run_isolated(tmp_path, output.name)
    assert result is not None, why
    parameters = result["openapi"]["paths"]["/items/{key}/{slug}"]["get"]["parameters"]
    assert [p["schema"]["type"] for p in parameters] == ["string", "string"]
