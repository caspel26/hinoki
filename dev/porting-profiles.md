# Porting profiles

An API that already has clients has to keep answering the way they expect while it moves to Hinoki. A porting profile is an object you pass to the application that changes the error bodies, their OpenAPI description and, where the old framework differed, the byte form of the answers.

| Ported from | Profile | Measured against |
| --- | --- | --- |
| django-ninja | `hinoki.porting.django_ninja.PROFILE` | django-ninja 1.5.1, Django 6.0.1 ([guide](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile)) |
| FastAPI | `hinoki.porting.fastapi.PROFILE` | FastAPI 0.165.0, pydantic 2.14.4, Starlette 1.10.0 |
| Django REST framework | `hinoki.porting.django_rest_framework.PROFILE` | Django REST framework 3.18.3, Django 6.1.4 |
| Litestar | `hinoki.porting.litestar.PROFILE` | Litestar 2.25.0, msgspec 0.23.0 |

Each framework ran with debug off, and the expected bodies are pinned as literals in the tests. Other versions are not verified. Hinoki does not depend on any of these packages.

A profile never changes access rules, CSRF, `allowed_hosts`, CORS or the secure defaults of cookies. An explicit `Hinoki(...)` argument wins over the profile, and `replace` and `without` adjust one ([precedence](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile)).

## One application, any profile

The tables below are the answers of this application. Only the `profile` argument changes between them.

```python
from datetime import UTC, date, datetime
from decimal import Decimal

from hinoki import Access, Hinoki, http
from hinoki.auth import BearerAuth, Caller
from hinoki.porting import fastapi
from hinoki.errors import NotFound


class ItemIn(fastapi.Schema):  # reads "5" as 5, ignores unknown keys
    name: str
    qty: int


class Tokens(BearerAuth[None]):
    def resolve_token(self, token: str) -> Caller[None] | None:
        return Caller("ada", None) if token == "good" else None


@http.get("/items/{item_id}")
async def read(item_id: int) -> ItemIn:
    if item_id == 0:
        raise NotFound("no such item")
    return ItemIn(name="tea", qty=item_id)


@http.post("/items")
async def create(data: ItemIn) -> ItemIn:
    return data


@http.get("/values")
async def values() -> dict[str, object]:
    return {
        "at": datetime(2026, 1, 2, 3, 4, 5, 123456, UTC),
        "day": date(2026, 1, 2),
        "price": Decimal("1.50"),
        "name": "tè",
    }


@http.get("/me", access=Access(Tokens()))
async def me() -> str:
    return "ada"


app = Hinoki(include=[read, create, values, me], profile=fastapi.PROFILE)
```

## What every profile does and does not change

| Changed by the profile | Left to your code |
| --- | --- |
| error bodies, and for DRF and Litestar the status of invalid input | success status codes (`@http.post(..., status=201)`) |
| their description in the OpenAPI document | paths, parameter names and response models |
| the datetime form (DRF, Litestar) and cookie writing (DRF) | pagination, authentication providers and their `WWW-Authenticate` challenge |

A profile never changes access rules, CSRF, `allowed_hosts`, CORS or the secure defaults of cookies. An explicit `Hinoki(...)` argument wins over it, and `replace` and `without` adjust one ([precedence](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile)). `hinoki check` lists every effect with where it came from.

Differences that are the same under all three profiles:

- A request that needs a JSON body and sends none, or another content type, answers `415`.
- A `Decimal` in a plain dictionary is written as a string (`"1.50"`).
- A rejected credential answers with Hinoki's `Invalid credentials.` text; only a missing one takes the framework's wording.
- A timeout keeps Hinoki's error body.

## FastAPI

The whole port is in [migrate from FastAPI](https://hinoki.caspel.dev/dev/migrating-from-fastapi.md).

`Hinoki(..., profile=fastapi.PROFILE)` with `from hinoki.porting import fastapi`.

| Request | Status | Body |
| --- | --- | --- |
| `GET /items/0` | `404` | `{"detail":"no such item"}` |
| `GET /items/x` | `422` | `{"detail":[{"type":"int_parsing","loc":["path","item_id"],"msg":"Input should be a valid integer, unable to parse string as an integer"}]}` |
| `POST /items {"name":"a","qty":"x"}` | `422` | `{"detail":[{"type":"int_parsing","loc":["body","qty"],"msg":"Input should be a valid integer, unable to parse string as an integer"}]}` |
| `POST /items {"name":"a"}` | `422` | `{"detail":[{"type":"missing","loc":["body","qty"],"msg":"Field required"}]}` |
| `GET /me` | `401` | `{"detail":"Not authenticated"}` |
| `GET /nope` | `404` | `{"detail":"Not Found"}` |
| `DELETE /items/1` | `405` | `{"detail":"Method Not Allowed"}` |
| `GET /values` | `200` | `{"at":"2026-01-02T03:04:05.123456+00:00","day":"2026-01-02","price":"1.50","name":"tè"}` |

A body that is not JSON answers `422` with one entry, `{"type":"json_invalid","loc":["body"],"msg":"JSON decode error"}`. An unhandled exception answers `500` with the plain text `Internal Server Error`.

### Differences from FastAPI

| FastAPI wrote | Hinoki with the profile |
| --- | --- |
| an `input` key in each `422` entry | no `input`: rejected input is never echoed |
| the position and parser message of a JSON error | `loc` is `["body"]`, without position |
| `422` `missing` for a request without a body | `415` |
| `1.5` for a `Decimal` in a plain dictionary | `"1.50"` |
| `HTTPException(detail={...})` with structured detail | an application error carries a text message; write another shape with your own `error_formatter` |

Messages of rules that have no pydantic twin in `errors.pydantic_entries` become `value_error` entries with Hinoki's text.

## Django REST framework

`Hinoki(..., profile=drf.PROFILE)` with `from hinoki.porting import django_rest_framework as drf`.

| Request | Status | Body |
| --- | --- | --- |
| `GET /items/0` | `404` | `{"detail":"no such item"}` |
| `GET /items/x` | `400` | `{"item_id":["A valid integer is required."]}` |
| `POST /items {"name":"a","qty":"x"}` | `400` | `{"qty":["A valid integer is required."]}` |
| `POST /items {"name":"a"}` | `400` | `{"qty":["This field is required."]}` |
| `POST /items [1]` | `400` | `{"non_field_errors":["Invalid data. Expected a dictionary, but got list."]}` |
| `GET /me` | `401` | `{"detail":"Authentication credentials were not provided."}` |
| `DELETE /items/1` | `405` | `{"detail":"Method \"DELETE\" not allowed."}` |
| `GET /values` | `200` | `{"at":"2026-01-02T03:04:05.123456Z","day":"2026-01-02","price":"1.50","name":"tè"}` |

Nested objects and list positions become nested keys: `{"items":{"1":{"qty":["A valid integer is required."]}}}`.

| Rule | Message |
| --- | --- |
| missing field | `This field is required.` |
| `null` | `This field may not be null.` |
| wrong integer, number, boolean, string | `A valid integer is required.`, `A valid number is required.`, `Must be a valid boolean.`, `Not a valid string.` |
| wrong UUID, date, datetime | `Must be a valid UUID.`, `Date has wrong format. ...`, `Datetime has wrong format. ...` |
| `ge`, `le` | `Ensure this value is greater than or equal to N.`, `... less than or equal to N.` |
| `min_length`, `max_length` | `Ensure this field has at least N characters.`, `... no more than N characters.` (`elements` for a list) |
| any other rule | Hinoki's own text |

A UTC datetime ends in `Z` and `Set-Cookie` is written the way Django writes it.

### Differences from Django REST framework

| DRF wrote | Hinoki with the profile |
| --- | --- |
| `next` and `previous` links in paginated lists | not provided: pagination keeps Hinoki's shape |
| `404` for a path that does not match a converter | `400` keyed by the parameter name |
| an HTML page for an unmatched URL or a `500` | Hinoki's JSON error body |
| `1.5` for a `Decimal` in a plain dictionary | `"1.50"` |
| `Unsupported media type "text/plain" in request.` | `415` with Hinoki's text |
| the parser message after `JSON parse error - ` | Hinoki's text after the same prefix |
| `201` where a view returns it | declare it: `@http.post(..., status=201)` |

## Litestar

`Hinoki(..., profile=litestar.PROFILE)` with `from hinoki.porting import litestar`.

| Request | Status | Body |
| --- | --- | --- |
| `GET /items/0` | `404` | `{"status_code":404,"detail":"no such item"}` |
| `POST /items {"name":"a","qty":"x"}` | `400` | `{"status_code":400,"detail":"Validation failed for POST /items","extra":[{"message":"Expected `int`, got `str`","key":"qty","source":"body"}]}` |
| `POST /items {"name":"a"}` | `400` | `{"status_code":400,"detail":"Validation failed for POST /items","extra":[{"message":"Object missing required field `qty`","key":"data","source":"body"}]}` |
| `GET /me` | `401` | `{"status_code":401,"detail":"Unauthorized"}` |
| `GET /nope` | `404` | `{"status_code":404,"detail":"Not Found"}` |
| `DELETE /items/1` | `405` | `{"status_code":405,"detail":"Method Not Allowed"}` |
| `GET /values` | `200` | `{"at":"2026-01-02T03:04:05.123456Z","day":"2026-01-02","price":"1.50","name":"tè"}` |

As in Litestar, only the first problem is reported. An unhandled exception answers `500 {"status_code":500,"detail":"Internal Server Error"}`.

Messages are reproduced for a missing field, a wrong type and the bounds `ge`, `le`, `min_length`, `max_length`; other rules keep Hinoki's text.

### Differences from Litestar

| Litestar wrote | Hinoki with the profile |
| --- | --- |
| `201` for every successful `POST` | declare it: `@http.post(..., status=201)` |
| `404` for a path parameter of the wrong type | `400` naming the parameter |
| the position in a JSON error | `JSON is malformed`, without position |
| `400` for a request without a body | `415` |

## Moving an API step by step

1. Export the old OpenAPI document and generate the routes and schemas: `hinoki import openapi spec.json --output src/legacy_api --profile fastapi` (or `django-rest-framework`, `litestar`). The generated schemas derive from that profile's `Schema`; handlers raise `NotImplementedError` ([import](https://hinoki.caspel.dev/dev/import-openapi.md)). A FastAPI document also lists `HTTPValidationError` and `ValidationError` schemas, which the application does not need.
2. Pass the profile: `Hinoki(include=..., profile=fastapi.PROFILE)`.
3. Fill in the handlers, declaring success statuses that differ from Hinoki's.
4. Send the same requests to the old and the new server with [`hinoki parity`](https://hinoki.caspel.dev/dev/parity.md) and read every difference against the tables above.

## Your own profile

`Profile` is not tied to these frameworks. Give it the formatter and the contract your clients expect; `validation_status` documents the status your formatter uses for invalid input.

```python
import json

from hinoki import Schema
from hinoki.errors import ErrorContract, ErrorEvent
from hinoki.http import Response
from hinoki.profiles import Profile
from hinoki.settings import ResponseSettings


class LegacyError(Schema):
    message: str


def legacy_errors(event: ErrorEvent) -> Response:
    status = 400 if event.status == 422 else event.status
    body = json.dumps({"message": event.message or event.code})
    return Response(
        status, body, headers=event.headers, content_type="application/json"
    )


LEGACY = Profile(
    name="legacy",
    error_formatter=legacy_errors,
    error_contract=ErrorContract(
        body=LegacyError, code_field=None, validation_status=400
    ),
    response=ResponseSettings(datetime_utc="Z"),
)
```

## Reference

| Module | Names |
| --- | --- |
| `hinoki.porting.fastapi` | `PROFILE`, `Schema`, `FilterSet`, `error_formatter`, `FastAPIError`, `FastAPIValidationError` |
| `hinoki.porting.django_rest_framework` | `PROFILE`, `Schema`, `FilterSet`, `error_formatter`, `DRFError`, `DRFValidationError` |
| `hinoki.porting.litestar` | `PROFILE`, `Schema`, `FilterSet`, `error_formatter`, `LitestarError`, `LitestarValidationError` |

`Schema` reads loose input and ignores unknown keys; `FilterSet` ignores unknown query keys. Both are opt-in: the profile does not change schemas declared on `hinoki.Schema`.
