---
status: implemented
related:
  - openapi.md
  - cli.md
  - authentication.md
  - errors.md
  - function-endpoints.md
---

# Import an OpenAPI document

`hinoki import openapi` reads an OpenAPI 3.0, 3.1 or 3.2 document in JSON and writes a Hinoki package: one `Schema` per component, an error catalogue, `Access` policies, and a `RouteGroup` per tag whose handlers are stubs that raise `NotImplementedError`. It is a starting point for porting an existing API, not a code generator for the business logic. The routes, parameters, status codes and operation ids come out the way the document describes them, so the OpenAPI document of the new application can be compared with the old one.

```sh
hinoki import openapi spec.json                                    # preview on standard output
hinoki import openapi spec.json --output src/legacy_api --package legacy_api
hinoki import openapi spec.json --output src/legacy_api --check    # exit 1 if a re-run would change a file
hinoki import openapi spec.json --output src/legacy_api --verify   # generate, then compare
```

The command is deterministic (no timestamps, the same document gives the same bytes) and idempotent. It only reads the document as data: nothing in it is executed, evaluated or fetched, and a `$ref` to another file or a URL is never followed.

| Option | Meaning |
| --- | --- |
| `SPEC` | OpenAPI document. JSON only: a `.yaml` or `.yml` file is refused, convert it first. |
| `--output DIR` | Package directory. Without it the files are printed, each after a `# ---- path ----` line. |
| `--package NAME` | Dotted import path of `--output`; the default is the directory name. |
| `--check` | Plan the run without writing; exit `1` if any file would be created, changed or conflicts. |
| `--verify` | After writing, import the package in an isolated interpreter and compare (below). |
| `--profile django-ninja` | Derive the generated schemas and query classes from the [profile's](migrating-from-django-ninja.md#the-profile) `Schema` (`hinoki.porting.django_ninja.Schema`: loose input, unknown keys ignored) instead of `hinoki.Schema`. Nothing else changes. |
| `--profile fastapi`, `django-rest-framework`, `litestar` | The same with that [porting profile's](porting-profiles.md) `Schema`. |

Exit status: `0` done, `1` a conflict, a `--check` difference or a `--verify` mismatch, `2` the document, the output directory or the options cannot be used (the message names the reason).

## What it writes

```text
legacy_api/__init__.py        empty
legacy_api/schemas.py         generated: one Schema per component, plus a Query/Body class per operation
legacy_api/errors.py          generated: errors.define(...) catalogue and an optional ErrorContract
legacy_api/security.py        generated: provider stubs and Access policies
legacy_api/routes.py          generated: routes: list[Includable] = [...]
legacy_api/api/<tag>.py       hand-owned after the first write: one RouteGroup per tag
legacy_api/hinoki-import.json manifest: spec hash, file hashes, names, renames, skipped operations, TODOs
```

For `GET /idps/{idp-id}` (`operationId: get_idp`, tag `identity`, a bearer scheme at the root, a `page` query parameter and a 404 that shares the `Error` component) it writes:

<!-- doctest: skip reason="fragment: RouteGroup is defined outside this block" -->
```python
# legacy_api/api/identity.py
identity = RouteGroup(tags=("identity",), access=security.bearer_access)


@identity.get(
    "/idps/{idp_id}",  # TODO(rename): path parameter 'idp-id' -> 'idp_id'
    operation_id="get_idp",
    errors=(errors.Http404,),
)
async def get_idp(idp_id: UUID, query: http.Query[schemas.GetIdpQuery]) -> schemas.Idp:
    "Read one identity provider."
    raise NotImplementedError("get_idp")
```

<!-- doctest: skip reason="fragment: Schema is defined outside this block" -->
```python
# legacy_api/schemas.py
class Idp(Schema):
    id: UUID
    class_: Annotated[
        str, Field(max_length=64, alias="class")
    ]  # a keyword keeps its wire name
    display_name: Annotated[str, Field(max_length=80)] | None | Unset = UNSET
    kind: Literal["oidc", "saml"]


class GetIdpQuery(Schema):
    page: Annotated[int, Field(ge=1)] | Unset = UNSET
```

<!-- doctest: skip reason="fragment: define is defined outside this block" -->
```python
# legacy_api/errors.py
Http404 = define(
    "Http404", code="http_404", status=404, message="No such provider."
)  # TODO(code): replace with the application's error code
contract = ErrorContract(body=schemas.Error, code_field="code")
```

Every operation keeps its `operation_id=` exactly as written in the document (a string literal, never an identifier), so `operationId` survives even when the Python function had to be renamed. Write methods (`post`, `put`, `patch`, `delete`) get `atomic=True`. Wire it up like any route list:

<!-- doctest: skip reason="imports legacy_api, a module of the reader's own project or an optional dependency" -->
```python
from hinoki import Hinoki
from legacy_api import errors
from legacy_api.routes import routes

app = Hinoki(include=routes, error_contract=errors.contract)
```

## Names

Every name comes from the original through one shared routine (`hinoki.sourcenames`, also used by `hinoki db introspect`):

* Only ASCII letters and digits count; other characters, including non-ASCII letters, separate words, so no look-alike identifier can appear.
* A keyword, soft keyword or builtin gets a trailing `_` (`class` becomes `class_`, kept under `Field(alias="class")`), and so does a name the generated module imports (`datetime`, `validate`). A field may keep a builtin name such as `id`.
* A name longer than 64 characters is cut and ends in 8 hex digits of the original's hash, so two long names never collide. Collisions get a numeric suffix.
* Strings are written with a double-quoted literal that escapes control, bidirectional and non-printable characters, and an unpaired surrogate. Comments drop line breaks and control characters.
* File names come from tags: lower case, case-insensitively unique, never a stdlib module name or a name the package itself uses (`errors`, `schemas`, `security`, `routes`, `http`, `api`). Untagged operations go to `default`.

The manifest records every original-to-Python name. A re-run reuses each recorded name and only gives new originals a free one, so a hand-owned file that refers to `schemas.Item2` never finds another class under that name.

For example, `/items/{a-b}/{a_b}` becomes `/items/{a_b}/{a_b2}`. Each placeholder keeps the type of its original parameter.

## Re-running

* Generator-owned files (`schemas.py`, `errors.py`, `security.py`, `routes.py`, the manifest) are rewritten only while they still match the hash the manifest recorded. If you edited one, the new text goes to `<file>.new`, the file is not touched and the command exits `1`.
* A hand-owned `api/<tag>.py` is created once. On a re-run it is read with `ast` (never imported) and a stub is appended at the end, under a `# --- added by hinoki import openapi ---` line, for each operation whose `operation_id=` or function name is not in the file yet. A file that does not parse stops the run before anything is written (exit `1`).
* An operation that left the document is not deleted from your file; it is listed as `removed from the document (kept)`.
* The output directory must be new, empty or hold a previous `hinoki-import.json`. A symlink anywhere under it is refused, and so is a manifest whose names are not identifiers, that records one name twice in a scope, or that records a name the generator reserves, such as `Schema` for a class. The command exits `2` and writes nothing. There is no `--force`.

## What is translated

| Document | Generated |
| --- | --- |
| path parameter | typed positional argument (`str`, `int`, `float`, `bool`, `UUID`; any other format is `str`); a name that is not an identifier is renamed in the path and listed under `renames` |
| query parameters | one `<Operation>Query(Schema)` taken as `http.Query[...]`, keeping constraints and wire names |
| header and cookie parameters | not bound: the handler takes `request: http.Request` and a `# TODO(header)` line says what to read; listed under `not_bound` |
| JSON request body (object) | `body: schemas.X` |
| form-urlencoded, XML | `form: http.Form[...]`, `body: http.XML[...]` |
| multipart | `http.UploadedFile` per binary property, `http.Form[...]` for the text properties |
| any other body, or a non-object | `request: http.Request` and a TODO |
| lowest 2xx with a JSON schema | return annotation and `status=` when not 200; `204` is `-> None`; a 200 without a body is `-> http.Response` (so it is not documented as `204`); a non-JSON body or a union is `-> http.Response` with a TODO |
| `type`/`format` | `str`, `int`, `float`, `bool`, `UUID`, `datetime`, `date`, `bytes`, `list[T]`, `dict[str, T]`; `format: email` becomes `Field(format="email")` |
| `enum`, `const` | `Literal[...]` (scalars of one type) |
| `minLength`, `maxLength`, `pattern`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, integer `multipleOf` | `Field(...)`. An invalid constraint is dropped with a TODO as described below |
| `required`, `nullable: true`, `type: [T, "null"]`, scalar `default` | plain, `| None`, `| Unset = UNSET`, `= default` |
| `oneOf`, `anyOf` | `A | B`, with `Field(discriminator=...)` when every member has the property as a one-value `Literal` |
| `allOf` | a subclass of the single `$ref`, otherwise one merged class (conflicting properties keep the first and add a TODO) |
| a component | one class, or an alias such as `Kind = Literal[...]` |

Operations are written sorted by module, path and method. `HEAD`, `OPTIONS` and `TRACE`, and a path the router refuses (`/files/{name}.json`), are written commented out under a `# TODO` and listed as `skipped`.

String lengths must be integers from 0 through 2⁶². For example, `"minLength": -1` is omitted with a `TODO(schema)`. If both lengths are valid individually but the minimum exceeds the maximum, both are omitted. Patterns rejected by the Rust regex engine are omitted with a TODO. Hinoki imports `multipleOf` only for an integer schema with a positive integer step, such as `{"type": "integer", "multipleOf": 2}`. A default for an enum must be a member of the same scalar type. For example, `true` is omitted as a default for `[1, 2]`.

### Security

Each scheme becomes a provider class in `security.py`, and each distinct requirement list an `Access` policy. Every provider raises `NotImplementedError` until you implement it, so an unimplemented scheme answers `500`, never open. `http` bearer is a `BearerAuth`, `apiKey` in a header a `HeaderAuth` with that header; `basic`, `apiKey` in a query or cookie, `oauth2`, `openIdConnect` and `mutualTLS` are a `BaseAuth` stub with a TODO. Alternatives are `AnyOf(...)`; a requirement that names several schemes is a stub that fails closed. Scopes become a generated `Scope(Permission)` enum and `Access(permissions=[...])`. A root `security` is the access of every `RouteGroup`; an operation whose `security` is `[]` gets `access=Public("declared public by the imported OpenAPI document")`.

### Errors

Every distinct 4xx and 5xx status becomes `errors.define("Http<status>", ...)` with the first description as message, listed in the `errors=` of the operations that declare it. When every error body in the document is the same schema and it has a required string field named `code`, `error`, `error_id` or `type`, that schema is the `ErrorContract` (pass `errors.contract` to `Hinoki(error_contract=...)`). The codes are `http_<status>` with a `TODO(code)`, because the document does not say which code goes with which status; when the field has an enum the values are listed in a comment, or one class per value when the document has a single error status. Different error bodies produce no contract and a TODO.

## Not supported

These are never guessed: each is written as a `# TODO(...)` comment (and in the manifest `todos`), and the property is typed `str` or omitted where noted.

* `not`, `if`/`then`/`else`, `dependentSchemas`, `dependentRequired`, `patternProperties`, `propertyNames`, `unevaluatedProperties`, `unevaluatedItems`, `prefixItems`, `contains`, `minProperties`, `maxProperties`, `readOnly`, `writeOnly`, `xml`, `externalDocs`, `callbacks`, `links`. Top-level `webhooks` are ignored without a note.
* `discriminator.mapping`, an enum of mixed or non-integer types, a float `multipleOf`, an object or array `default`, array `minItems`/`maxItems`/`uniqueItems` (kept as a `list`), `examples` (dropped).
* A recursive `$ref` (the edge that closes the cycle is typed `str`), a `$ref` chain longer than 32, and an external `$ref`.
* A property name that cannot be a `Schema` alias (it contains `.`, `[`, `]` or a control character): the field is omitted.
* A bare union as a response (Hinoki refuses it; the handler returns `http.Response`).
* Header and cookie parameters, `HEAD`/`OPTIONS`/`TRACE` operations, other 2xx statuses than the lowest, `default` and 3xx responses, and links between operations.
* A date or date-time path parameter is typed `str` with a TODO: the router binds only `str`, `int`, `float`, `bool` and `UUID`.

## Limits

The command refuses the document with exit `2`, naming the limit: more than 16 MiB, JSON nested deeper than 64 levels (checked before the document is parsed), more than 2000 operations, 5000 schemas, 500 properties in an object, 1000 enum values or 64 path segments, a `$ref` to a missing node, two paths that are the same route (`/a/{x}` and `/a/{y}`), and an `operationId` used by two operations (Hinoki refuses a repeated one). Nothing is written in any of these cases.

Schema conversion also stops at a shared budget of 20,000 visits and 64 Mi characters of accumulated type text. Reused references count toward these limits whenever they are expanded. Malformed containers also cause exit `2`. For example, `"components": null` must be replaced with an object or omitted, and `enum`, `allOf`, `oneOf` and `anyOf` used in schemas must be arrays.

## Verify

`--verify` imports the generated package in a `python -I` subprocess, builds the application with the generated error contract, runs the access, atomic, pagination and string-limit rules, and compares the regenerated OpenAPI document with the input. The subprocess receives only `PATH` and `LANG` from the parent's environment, plus `SYSTEMROOT` on Windows, when those variables are set. The comparison passes when:

* the set of `(method, path with each {x} as {}, operationId)` is equal, minus the skipped operations;
* path parameter names are equal after the manifest's renames, query parameter names are equal, and the header and cookie parameters are exactly the `not_bound` ones;
* a bound request body has the same media types;
* every status of the input (minus the TODO-listed ones) is present, and the regenerated document adds only `401`, `403`, `422` and `429`.

The rules may report missing access (`HNK-ACC-001`), unpaginated lists (`HNK-API-003`) and unbounded strings (`HNK-SCH-002`), which are what an imported API usually lacks; any other violation is a mismatch. Exit `0` means the generated package matches the document on those points; it says nothing about behaviour, because every handler still raises `NotImplementedError`.
