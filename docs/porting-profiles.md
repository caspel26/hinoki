---
status: implemented
related:
  - migrating-from-django-ninja.md
  - errors.md
  - import-openapi.md
---

# Porting profiles

An API that already has clients has to keep answering the way they expect while it moves to Hinoki. A porting profile is an object you pass to the application that changes the error bodies, their OpenAPI description and, where the old framework differed, the byte form of the answers.

| Ported from | Profile | Measured against |
| --- | --- | --- |
| django-ninja | `hinoki.compat.django_ninja.PROFILE` | django-ninja 1.5.1, Django 6.0.1 ([guide](migrating-from-django-ninja.md#the-profile)) |
| FastAPI | `hinoki.compat.fastapi.PROFILE` | FastAPI 0.165.0, pydantic 2.14.4, Starlette 1.10.0 |
| Django REST framework | `hinoki.compat.django_rest_framework.PROFILE` | Django REST framework 3.18.3, Django 6.1.4 |
| Litestar | `hinoki.compat.litestar.PROFILE` | Litestar 2.25.0, msgspec 0.23.0 |

Each framework ran with debug off, and the expected bodies are pinned as literals in the tests. Other versions are not verified. Hinoki does not depend on any of these packages.

A profile never changes access rules, CSRF, `allowed_hosts`, CORS or the secure defaults of cookies. An explicit `Hinoki(...)` argument wins over the profile, and `replace` and `without` adjust one ([precedence](migrating-from-django-ninja.md#the-profile)).

## FastAPI

```python
from hinoki import Hinoki, http
from hinoki.compat import fastapi
from hinoki.errors import NotFound


class ItemIn(fastapi.Schema):  # reads "5" as 5, ignores unknown keys
    name: str
    qty: int


@http.get("/items/{item_id}")
async def read(item_id: int) -> ItemIn:
    raise NotFound("no such item")


@http.post("/items")
async def create(data: ItemIn) -> ItemIn:
    return data


app = Hinoki(include=[read, create], profile=fastapi.PROFILE)
```

| Request | Answer |
| --- | --- |
| `GET /items/1` | `404 {"detail":"no such item"}` |
| `POST /items` with `{"name": "a", "qty": "x"}` | `422 {"detail":[{"type":"int_parsing","loc":["body","qty"],"msg":"Input should be a valid integer, unable to parse string as an integer"}]}` |
| `GET /nope` | `404 {"detail":"Not Found"}` |
| an unhandled exception | `500 Internal Server Error` as plain text |

JSON spacing and the datetime form (`+00:00`) are already Hinoki's defaults.

Not emulated: the `input` key of a `422` entry (Hinoki never echoes rejected input), the position and parser text of a JSON error, and the answer to a request without a body.

## Django REST framework

```python
from hinoki.compat import django_rest_framework as drf

app = Hinoki(include=[read, create], profile=drf.PROFILE)
```

| Request | Answer |
| --- | --- |
| `GET /items/1` | `404 {"detail":"no such item"}` |
| `POST /items` with `{"name": "a", "qty": "x"}` | `400 {"qty":["A valid integer is required."]}` |
| `POST /items` with `[1]` | `400 {"non_field_errors":["Invalid data. Expected a dictionary, but got list."]}` |
| `DELETE /items` | `405 {"detail":"Method \"DELETE\" not allowed."}` |

Nested objects and list positions become nested keys: `{"items":{"1":{"qty":["A valid integer is required."]}}}`. Messages are reproduced for a missing or null field, a wrong type (integer, number, boolean, string, UUID, date, datetime, object) and the bounds `ge`, `le`, `min_length`, `max_length`; other rules keep Hinoki's text. A UTC datetime ends in `Z` and `Set-Cookie` is written the way Django writes it.

An unmatched route and a `500` keep Hinoki's body (Django answers HTML). Not emulated: pagination with `next` and `previous` links, and the parser text of a JSON error.

## Litestar

```python
from hinoki.compat import litestar

app = Hinoki(include=[read, create], profile=litestar.PROFILE)
```

| Request | Answer |
| --- | --- |
| `GET /items/1` | `404 {"status_code":404,"detail":"no such item"}` |
| `POST /items` with `{"name": "a", "qty": "x"}` | `400 {"status_code":400,"detail":"Validation failed for POST /items","extra":[{"message":"Expected \`int\`, got \`str\`","key":"qty","source":"body"}]}` |
| `GET /nope` | `404 {"status_code":404,"detail":"Not Found"}` |

As in Litestar, only the first problem is reported. A UTC datetime ends in `Z`.

Not emulated: a path parameter of the wrong type (Litestar answers `404`, Hinoki `400`), messages for rules other than a missing field, a wrong type and the four bounds, the position in a JSON error and the answer to a request without a body.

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

## Importing an OpenAPI document

[`hinoki import openapi`](import-openapi.md) accepts `--profile fastapi`, `--profile django-rest-framework` and `--profile litestar`, so the generated schemas derive from that profile's `Schema`.
