# Migrate from Django and django-ninja

This page is for a team that already runs a Django API written with django-ninja and ports it to Hinoki one endpoint at a time, keeping the wire contract its clients depend on. It maps concepts, names what Hinoki can do for the port, and says plainly what it cannot.

Three tools do most of the work: [`hinoki import openapi`](https://hinoki.caspel.dev/dev/import-openapi.md) writes the routes and schemas from the old API's OpenAPI document, [`hinoki parity`](https://hinoki.caspel.dev/dev/parity.md) compares the old and the new server request by request, and [the `django-ninja` profile](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile) makes Hinoki answer in the shapes django-ninja writes.

The left column of every table names a Django or django-ninja concept as the port starts from it. What this page states about django-ninja's behaviour was run on django-ninja 1.5.1 with Django 6.0.1 (debug off, Django's test client) and is pinned as literal expected values in `tests/profiletest.py`; anything else about those libraries is not asserted here. Other versions are not verified.

## Concept mapping

| Django / django-ninja | Hinoki | Page |
| --- | --- | --- |
| `urls.py`, `NinjaAPI`, `Router`, `api.add_router` | the `routes` list, `Mount`, `RouteGroup` (functions) or `API` classes | [routes](https://hinoki.caspel.dev/dev/routes.md), [function endpoints](https://hinoki.caspel.dev/dev/function-endpoints.md), [class endpoints](https://hinoki.caspel.dev/dev/class-endpoints.md) |
| `@router.get(..., response=, operation_id=, tags=)` | `@http.get(..., operation_id=, tags=)` or `@group.get(...)`; the return annotation is the response | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md) |
| ninja `Schema`, pydantic `BaseModel` | `Schema`, Hinoki's own validator (no pydantic) | [schemas](https://hinoki.caspel.dev/dev/schemas.md), [validation](https://hinoki.caspel.dev/dev/schema-validation.md) |
| `ModelSchema` | `derive`, `Schema.from_model` | [model schemas](https://hinoki.caspel.dev/dev/model-schemas.md) |
| path and query parameters, `Query[...]`, `Form[...]`, `File`, `UploadedFile` | typed path parameters, `Query[Schema]`, `Form[...]`, `UploadedFile` | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md) |
| `Header[...]`, `Cookie[...]` parameters | no binding: declare `request: Request` and read `request.headers` and `request.cookies` | [endpoints](https://hinoki.caspel.dev/dev/endpoints.md), [cookies](https://hinoki.caspel.dev/dev/cookies.md) |
| `auth=` (`HttpBearer`, `APIKeyHeader`), `request.auth` | `Access(auth=..., permissions=...)`, `BearerAuth`, `HeaderAuth`, `AnyOf`, a `Caller` parameter | [authentication](https://hinoki.caspel.dev/dev/authentication.md) |
| an endpoint without `auth=` | `access=Public("reason")`, listed by `hinoki check` | [authentication](https://hinoki.caspel.dev/dev/authentication.md#declare-a-public-action-with-a-reason) |
| a `GET` operation, which answers `HEAD` with `405` | `Hinoki(implicit_head=False)`, `Mount(..., implicit_head=...)`, `Admin(..., implicit_head=...)`, or `head=False` on the actions that write; `GET` actions declared with `atomic=True` or `atomic=db.NoTransaction(...)` default to `head=False`, while other `GET` actions answer `HEAD` by default | [turn off `HEAD`](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head) |
| the application's own user object behind a token (`request.user`, `request.auth` turned into a user) | `Access(user=lookup_user(Model, "column"))` or your own resolver: one lookup per request, read as `Caller[User]` | [load your application's user](https://hinoki.caspel.dev/dev/user-resolution.md) |
| options that several operations share, such as `auth=` and `tags=` | the same options once on an `API` class (keywords next to `path=`) or a `RouteGroup`; an action's own `access=` replaces the default, while its `tags=` and `errors=` are added to it | [class defaults](https://hinoki.caspel.dev/dev/class-endpoints.md#class-defaults-and-overrides), [group defaults](https://hinoki.caspel.dev/dev/function-endpoints.md#group-defaults-and-overrides) |
| `Model.objects.filter(owner=request.user)` repeated in every list, detail, update and delete | `scope=owned_by(Model, "column")` on `crud(...)`: a foreign row answers `404`, like a missing one; on an integer column pass `key=from_user("id")` (the plain form raises `RegistrationError`) | [rows owned by the caller](https://hinoki.caspel.dev/dev/crud-scope.md#rows-owned-by-the-caller) |
| a probe route that must not carry the headers a middleware adds to every response | `security_headers=False` and `request_id=False` on a `GET` action; an unmatched `404` and a `405` keep the application's headers | [route header opt-out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out) |
| `SECURE_PROXY_SSL_HEADER`, `USE_X_FORWARDED_HOST`, a proxy in front of the app | `server.trusted_proxies`, `trust_forwarded_host` and `forwarded_headers = "forwarded"` for the RFC 7239 `Forwarded` header | [the `Forwarded` header](https://hinoki.caspel.dev/dev/web-security.md#the-forwarded-header), [`X-Forwarded-*` and the forwarded host](https://hinoki.caspel.dev/dev/web-security.md#reverse-proxies-and-request-ids) |
| mapping `IntegrityError` and validation failures of a generated endpoint to your own answers | `crud(..., errors=CrudErrors(duplicate=, validation=, not_found=, reference=))` | [choose the error answers](https://hinoki.caspel.dev/dev/crud-errors.md#choose-the-error-answers) |
| `inspectdb`, `managed = False`, `migrate --fake` for a database Django did not create | `hinoki db introspect`, `hinoki check --live` with the opt-in rule `HNK-DB-004`, `hinoki migrations adopt` | [adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database), [live defaults](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults) |
| `HttpError`, `Http404`, exception handlers | `APIError` subclasses, `errors.define`, `errors=(...)`, `app.error_handler`, `error_formatter` | [errors](https://hinoki.caspel.dev/dev/errors.md) |
| `ATOMIC_REQUESTS`, `transaction.atomic`, `on_commit` | `atomic=True`, `db.atomic`, `after_commit`, `APIError(commit=True)` | [transactions](https://hinoki.caspel.dev/dev/transactions.md) |
| middleware | typed `Middleware`, application-wide or per action | [middleware](https://hinoki.caspel.dev/dev/middleware.md) |
| signals (`pre_save`, `post_save`, `post_delete`) | model lifecycle hooks; typed `Created`, `Updated` and `Deleted` events with explicit handlers | [model hooks](https://hinoki.caspel.dev/dev/model-hooks.md), [events](https://hinoki.caspel.dev/dev/events.md) |
| management commands | `Command` classes run as `hinoki manage NAME` | [modules](https://hinoki.caspel.dev/dev/modules.md), [CLI](https://hinoki.caspel.dev/dev/cli.md#manage) |
| `Model.full_clean()`, validators | model field constraints and validators raise `ModelValidationError` before any SQL | [models](https://hinoki.caspel.dev/dev/models.md) |
| `makemigrations`, `migrate` | `hinoki migrations plan` and `apply`; `hinoki migrations adopt` records a database Hinoki did not create; `hinoki db introspect` writes models for its tables | [migrations](https://hinoki.caspel.dev/dev/migrations.md), [CLI](https://hinoki.caspel.dev/dev/cli.md#db) |
| `on_delete=CASCADE` enforced by Django | a database constraint, or `foreign_key(..., enforce="python")` | [relations](https://hinoki.caspel.dev/dev/relations.md) |
| `settings.py` | a typed `AppSettings` subclass read from the environment | [settings](https://hinoki.caspel.dev/dev/settings.md) |
| `PageNumberPagination`, `LimitOffsetPagination`, `@paginate` | `pagination=PageNumberPagination(...)`, `LimitOffsetPagination(envelope=...)`, cursor pagination | [pagination](https://hinoki.caspel.dev/dev/pagination.md) |
| CRUD helpers on top of ninja | `crud(...)` and `@crud(...)` | [CRUD](https://hinoki.caspel.dev/dev/crud.md) |
| `django-cors-headers` | the `cors` settings group | [web security](https://hinoki.caspel.dev/dev/web-security.md), [settings](https://hinoki.caspel.dev/dev/settings.md) |
| `ALLOWED_HOSTS`, `SECURE_*` | `allowed_hosts` and the `security` settings group | [web security](https://hinoki.caspel.dev/dev/web-security.md) |
| `django.core.cache` | `Cache`, `MemoryCache`, `DatabaseCache`, `RedisCache`, `settings.CacheSettings`, `ValueRecord`, `HashRecord` | [cache](https://hinoki.caspel.dev/dev/cache.md) |
| `send_mail`, email templates | `hinoki.mail` and email templates | [email](https://hinoki.caspel.dev/dev/email.md), [email templates](https://hinoki.caspel.dev/dev/email-templates.md) |
| `TestClient` | `ASGIClient` | [testing](https://hinoki.caspel.dev/dev/testing.md) |
| throttling | `rate_limit=RateLimit(...)` | [rate limit an action](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action) |
| `request.session` | `SessionModule` with `MemorySessionStore`, `DatabaseSessionStore` or `RedisSessionStore` | [sessions](https://hinoki.caspel.dev/dev/sessions.md) |
| default file storage | `hinoki.storage` | [storage](https://hinoki.caspel.dev/dev/storage.md) |
| outbound calls with `requests` or `httpx` | `hinoki.http.clients.HTTPClient`, `HTTPClient.fake` in tests | [HTTP clients](https://hinoki.caspel.dev/dev/http-clients.md) |

## The profile

Profiles for other frameworks are on [porting profiles](https://hinoki.caspel.dev/dev/porting-profiles.md).

`hinoki.porting.django_ninja.PROFILE` is a frozen `Profile`: a list of effects you pass to the application and can read back. It is an argument, not a setting, because its effects include functions and classes that environment variables cannot carry.

```python
from hinoki import Hinoki
from hinoki.porting import django_ninja as ninja
from hinoki.settings import AppSettings


class Settings(AppSettings):
    pass


app = Hinoki(settings=Settings, profile=ninja.PROFILE)
```

Four effects change the application (the first four rows), and four are building blocks a declaration opts into (the last four). `hinoki check` lists every one, with where its value came from, in a `Profile django-ninja:` section and in the JSON report ([inspect](https://hinoki.caspel.dev/dev/inspect.md#check)); startup logs `profile django-ninja: 4 app effects active`.

| Id | Effect | Level | What it does |
| --- | --- | --- | --- |
| E1 | `error_formatter` | app | an application error (any status it raises) or a framework 4xx becomes `{"detail": "text"}`; a `422` becomes `{"detail": [entries]}` with pydantic's `type`, `loc`, `msg` and, for a broken bound, `ctx`; an unmatched route, a `405`, a `500` and a `504` keep Hinoki's body |
| E2 | `error_contract` | app | the OpenAPI document describes those bodies, with no `enum` of codes (`ErrorContract(code_field=None)`, see [errors](https://hinoki.caspel.dev/dev/errors.md#describe-the-error-body-in-openapi)) |
| E3 | `response` | app | JSON with `, ` and `: ` separators, ASCII escapes, `application/json; charset=utf-8`, a UTC datetime as `Z`, fractions of a second cut to milliseconds ([JSON bytes](https://hinoki.caspel.dev/dev/codecs.md#match-another-stacks-json-bytes)) |
| E4 | `cookies` | app | `Set-Cookie` written in the form Django writes it ([cookie header form](https://hinoki.caspel.dev/dev/cookies.md#header-form)) |
| E5 | `schema_base` | declaration | `ninja.Schema`: reads `"5"` as `5` and `"yes"` as `True`, ignores unknown keys ([read loose input](https://hinoki.caspel.dev/dev/schema-validation.md#read-loose-input-coercelax)) |
| E6 | `filterset_base` | declaration | `ninja.FilterSet`: ignores unknown query keys |
| E7 | `pagination` | declaration | `ninja.LimitOffset`: `?limit=&offset=`, default limit 100, at most 1000 (a larger request is capped), answers `{"items": [...], "count": n}` |
| E8 | `crud_defaults` | declaration | `ninja.crud(...)`: `crud(...)` with `ninja.LimitOffset` and an unordered list (`stable_order=False`); an option you pass wins |

### Use the declaration helpers

The declaration-level effects apply only where you use them: a `Schema` keeps one meaning everywhere, and Hinoki does not change what a module declared before the application existed.

```python
from uuid import UUID

from hinoki import Public, db
from hinoki.porting import django_ninja as ninja
from hinoki.filters import Eq
from hinoki.orm import Model, field, pk


class AccessIn(ninja.Schema):
    count: int


class DeviceFilters(ninja.FilterSet):
    user_id: Eq[UUID]


@db.table("devices")
class Device(Model):
    id: int = pk()
    name: str = field(max_length=50)


class DeviceOut(ninja.Schema):
    id: int
    name: str


devices = ninja.crud(
    Device,
    path="/devices",
    read=DeviceOut,
    access=Public("the devices list is public in the port"),
    filters=DeviceFilters,
)
```

`ninja.Schema` is a `Schema` with `SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)`; a class that mixes it with a strict base is a registration error until you pass `config=` yourself. A lax schema does not take the native body validator, and a generated `crud(...)` that uses one leaves the native CRUD plan with the reason `lax_schema` ([lax schemas](https://hinoki.caspel.dev/dev/schema-validation.md#read-loose-input-coercelax)). With `Query[ninja.Schema]`, a query string is read leniently too (`yes` and `on` as `True`, a padded `" 5"` as `5`).

### Override or remove one effect

An explicit `Hinoki(...)` argument wins over the profile, the profile wins over the settings, and the settings win over the default. `replace` swaps an effect and `without` removes it; both return a new profile and refuse a name that is not an effect.

```python
from hinoki import Hinoki
from hinoki.porting import django_ninja as ninja
from hinoki.errors import ErrorEvent
from hinoki.http import Response


def envelope(event: ErrorEvent) -> Response | None:
    return Response(event.status, b'{"mine": true}', content_type="application/json")


mine = ninja.PROFILE.replace(error_formatter=envelope)
standard_cookies = ninja.PROFILE.without("cookies")
app = Hinoki(profile=standard_cookies, error_formatter=envelope)
```

`hinoki check` shows the formatter above as `argument` and the cookies as `removed`. A profile that sets `response` while `settings.response` differs from the default is a startup error that names both; `without("response", "cookies")` lets the settings decide.

For a custom profile such as `Profile(name="legacy", response=ResponseSettings(cookie_format=CookieFormat.DJANGO))`, `hinoki check` shows `cookie_format = "django"` under the response effect. If the profile sets the `cookies` effect explicitly, the report shows the effective format there.

### What the profile never changes

It does not touch access rules, same-origin and CSRF checks, `allowed_hosts`, CORS or the secure defaults of cookies: an unauthenticated route still answers `401`, a `Host` outside `allowed_hosts` is still refused, and `set_cookie` still writes `HttpOnly`, `Secure` and `SameSite=Lax` unless you pass otherwise. Importing `hinoki.porting.django_ninja` registers nothing, and an application that does not pass the profile writes the same bytes as before (both are tested).

## Facts run on django-ninja 1.5.1

Each row is a request sent to a small django-ninja application (debug off) and the answer it wrote. The last column is what Hinoki writes with the profile.

| Request to django-ninja | django-ninja wrote | With the profile |
| --- | --- | --- |
| `POST {"count": "x"}` to an `int` body parameter named `data` | `422 {"detail": [{"type": "int_parsing", "loc": ["body", "data", "count"], "msg": "Input should be a valid integer, unable to parse string as an integer"}]}` | the same bytes |
| a missing field, a broken `min_length`, `ge` or a bad boolean | entries `missing`, `string_too_short` with `"ctx": {"min_length": 3}`, `greater_than_equal` with `"ctx": {"ge": 5}`, `bool_parsing`; never an `input` key | the same bytes |
| `GET /q?n=abc&b=maybe` (plain query parameters) | `422` with `"loc": ["query", "n"]` and `["query", "b"]` | the same bytes on the ASGI server and on the Kiso server |
| a body that is not JSON; a `text/plain` body | `400 {"detail": "Cannot parse request body"}` for both | `400` for malformed JSON with that text; a `text/plain` body is `415` |
| a request without a valid bearer token | `401 {"detail": "Unauthorized"}` | the same bytes |
| `raise HttpError(404, "Nope")`; the same with `401`, `403`, `429`, `500`, `502`, `503` or `504` | `{"detail": "Nope"}` with that status, whatever it is | `raise` an `APIError` with that status and message: the same bytes, a 5xx included. Hinoki's own `401` texts (`Authentication is required.`, `Invalid credentials.`) are written as `Unauthorized`; a text your code chose is kept |
| `raise Http404` | `404 {"detail": "Not Found"}` | an `errors.NotFound` answers `{"detail": <its message>}`; the default message of `ObjectNotFound` is `Not found.`, so give the error the message `Not Found` to match |
| `PermissionDenied`, an unhandled exception, an unmatched URL | Django's HTML pages (`403`, `500`, `404`, `Content-Type: text/html; charset=utf-8`) | Hinoki's JSON body (`404`, `405`, `500` are not emulated) |
| a wrong method on a ninja path | `405`, body `Method not allowed`, `Allow` header | Hinoki's `405` with an `Allow` header |
| an extra key in a JSON body | accepted | accepted with `ninja.Schema`, `422 extra_forbidden` with a plain `Schema` |
| `{"count": "5"}`, `{"count": 5.0}` for an `int` | `200`, read as `5` | accepted with `ninja.Schema` |
| `?n=5.0` for an `int` query parameter | `200`, read as `5` | refused (`422`) even with `ninja.Schema`: the lax table reads `5` and `" 5"` but not the text `5.0` |
| `?b=yes`, `?b=on`, `?n=%205` on plain scalar query parameters | `200` | still `422`: only `Query[ninja.Schema]` is lax |
| `?zz=1` on plain query parameters | ignored | ignored |
| a datetime with microseconds, UTC | `"2026-01-02T03:04:05.123Z"` (cut, not rounded: `.999999` is `.999`) | the same; whole seconds are `...05Z` |
| a datetime at `+02:00`, a naive datetime | `...05.123+02:00`, `...05.123` | the same |
| `Decimal("1.50")`, a `UUID`, `é😀` | `"1.50"`, the hyphenated text, `"é😀"`; `, ` and `: ` separators; `Content-Type: application/json; charset=utf-8` | the same bytes |
| `LimitOffsetPagination` | `{"items": [...], "count": 250}`; default limit 100; `?limit=100000` returned all 250 (no maximum); `limit=0` is `422` `greater_than_equal` | `{"items": [...], "count": n}`; default 100; limit capped at 1000 (a deliberate bound); `limit=0` is the same entry |
| `PageNumberPagination` | `{"items": [...], "count": 25}`; `page=0` is `422` | `PageNumberPagination(envelope=items_and_count)` writes the same shape, with the same `page` and `page_size` parameter names; `page=0` is the same `422` entry |
| `response.set_cookie("sid", "abc", max_age=60, httponly=True, secure=True, samesite="Lax")` | `sid=abc; expires=<date>; HttpOnly; Max-Age=60; Path=/; SameSite=Lax; Secure` | the same order |
| `response.delete_cookie("old", path="/")` | `old=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/` | the same bytes |
| `HttpResponseRedirect("/elsewhere")` | `302`, `Location: /elsewhere`, an empty body, `Content-Type: text/html; charset=utf-8` | `302`, `Location`, an empty body, no `Content-Type` |

Not verified: other django-ninja and Django versions, a debug-on Django server, and anything about the Django admin, templates, forms or sessions.

## Port an API step by step

1. **Export the old OpenAPI document** as JSON (`hinoki import openapi` reads JSON only; convert YAML first). It is the contract the port is measured against.
2. **Start the project** with `hinoki new`, set `HINOKI_DATABASE_URL` to a **copy** of the production database and never to the database itself while the old API still writes ([CLI](https://hinoki.caspel.dev/dev/cli.md)).
3. **Adopt the schema.** `hinoki db introspect --output models.py` prints models for the tables (read-only), you keep them in an app, then `hinoki migrations adopt APP` records the existing database as that app's baseline without changing it, and `hinoki check --live` reports any drift between the models and the database ([migrations](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database), a worked run in [port an existing database and its users](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#port-an-existing-database-and-its-users)). A foreign key without `ON DELETE` can be enforced in Python with `foreign_key(..., enforce="python")`.
4. **Generate the routes.** `hinoki import openapi spec.json --output src/legacy_api --profile django-ninja` writes schemas that derive from `ninja.Schema`, an `errors.define` catalogue, security provider stubs that fail closed, and one `RouteGroup` per tag whose handlers raise `NotImplementedError`. `--check` and `--verify` keep a re-run honest ([import](https://hinoki.caspel.dev/dev/import-openapi.md)).
5. **Wire the application** with `Hinoki(profile=ninja.PROFILE)` and, if the old API used its own error envelope, an `error_formatter` of your own (an explicit argument wins over the profile).
6. **Implement the handlers**, security providers first. Replace `request.auth` with a `Caller` parameter, `Header[...]` and `Cookie[...]` with `request: Request`, signals with explicit events, and implicit public endpoints with `access=Public("reason")` ([authentication](https://hinoki.caspel.dev/dev/authentication.md)). Cache with `settings.CacheSettings`, and `ValueRecord` or `HashRecord` for single keys ([cache](https://hinoki.caspel.dev/dev/cache.md)).
7. **Compare the two servers.** `hinoki parity init --from-openapi spec.json --output parity.toml`, add cases that carry credentials as `{ env = ... }`, then `hinoki parity run parity.toml --ref OLD_URL --cand NEW_URL`. Record each accepted difference as a `[[divergence]]` with a reason; a listed difference that disappears exits `1` as `fixed` ([parity](https://hinoki.caspel.dev/dev/parity.md)).
8. **Switch traffic one route group at a time** when the parity run is clean. Do not let both servers write the same database at once without a plan for it.

## Port an existing database and its users

A port usually keeps the production database, and with it the users the old API knew. This walk-through ports one small slice of a legacy SQLite database: two tables, a token whose `sub` names a row of one of them, and a notes resource that shows each caller only their own rows. Every command and answer below was run on this checkout, on a project made by `hinoki new notes` with the Kiso server and a scratch SQLite database; the commands are written as if the project's `.venv` is active (prefix them with `uv run` otherwise). PostgreSQL has the same commands for `db introspect`, `check --live` and `migrations adopt`, but this run did not use it.

### 0. A project that can read the database

```sh
hinoki new notes
cd notes
```

A project made this way declares no database and reads no TOML file: its `ProjectSettings` has neither a `database` field nor `toml=`. Add both in `notes/settings.py` (the file keeps its docstring), and create `settings.toml` next to `hinoki.toml`: it lists the one host and the proxy used in step 4. The file is read only because the class names it ([settings](https://hinoki.caspel.dev/dev/settings.md#where-values-come-from)).

```python
# notes/settings.py
from hinoki import settings


class ProjectSettings(
    settings.AppSettings, prefix="NOTES_", dotenv=".env", toml="settings.toml"
):
    database: settings.DatabaseSettings
```

```toml
# settings.toml
allowed_hosts = ["app.example.com"]

[server]
trusted_proxies = ["127.0.0.1"]
forwarded_headers = "forwarded"
trust_forwarded_host = true
```

### 1. Models from the live schema

The starting point is a legacy SQLite database with these two tables and three notes (`legacy.db`, in the project directory):

```sh
sqlite3 legacy.db "
CREATE TABLE legacy_account (id integer PRIMARY KEY, subject varchar(64) NOT NULL UNIQUE,
  email varchar(120) NOT NULL, created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE legacy_note (id integer PRIMARY KEY, owner_id integer NOT NULL REFERENCES legacy_account(id),
  title varchar(100) NOT NULL, pinned boolean NOT NULL DEFAULT 0, \"delete\" boolean NOT NULL DEFAULT 0,
  created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX legacy_note_owner ON legacy_note(owner_id);
INSERT INTO legacy_account(subject, email) VALUES ('sub-alice', 'alice@example.test'), ('sub-bob', 'bob@example.test');
INSERT INTO legacy_note(owner_id, title) VALUES (1, 'alice one'), (1, 'alice two'), (2, 'bob one');"
```

Make the app's package, write the models into it and register the app (`--models` makes `app add` write the `models` and `migrations` keys of the `[[apps]]` entry in `hinoki.toml`; without it an app is API-only and gets neither). The directory must exist before `db introspect --output` writes into it.

```sh
mkdir -p notes/apps/legacy
touch notes/apps/__init__.py notes/apps/legacy/__init__.py
hinoki db introspect --database sqlite://legacy.db --output notes/apps/legacy/models.py
hinoki app add legacy --models notes.apps.legacy.models
```

```text
wrote notes/apps/legacy/models.py
registered app legacy in hinoki.toml
```

(The second line names the absolute path of `hinoki.toml`; it is shortened here.) `db introspect` only reads the database. The file it wrote, whole (the first line below names the file and is not part of its text):

```python
# notes/apps/legacy/models.py
"""Models generated by ``hinoki db introspect`` from sqlite://legacy.db.

Review before use: database defaults, unknown column types and skipped
tables are listed in comments."""

from datetime import datetime

from hinoki import db
from hinoki.orm import Model, OnDelete, field, foreign_key, pk
from hinoki.utils import utc_now


@db.table("legacy_account")
class LegacyAccount(Model):
    # TODO: the database generates id; Hinoki writes every column, so supply it in the application (see docs/models.md)
    id: int = pk()
    subject: str = field(max_length=64, unique=True)
    email: str = field(max_length=120)
    created_at: datetime = field(
        default_factory=utc_now
    )  # db default: CURRENT_TIMESTAMP


@db.table("legacy_note")
@db.indexed("owner_id")
class LegacyNote(Model):
    # TODO: delete (collides with Model.delete) cannot be a field; omitted
    # TODO: the database generates id; Hinoki writes every column, so supply it in the application (see docs/models.md)
    id: int = pk()
    owner_id: int = foreign_key(LegacyAccount, on_delete=OnDelete.NO_ACTION)
    title: str = field(max_length=100)
    pinned: bool = False  # db default: 0
    created_at: datetime = field(
        default_factory=utc_now
    )  # db default: CURRENT_TIMESTAMP
```

The recognised defaults became application defaults, and the column named `delete` was left out with a note. List the opt-in rule [`HNK-DB-004`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults) in the project's rule set (add `rules.Models.match_live_defaults(match="notes.apps.legacy.*"),` to the `RuleSet` in `notes/rules.py`) and `check --live` compares the models and the database, and tells you which values only the database would supply:

```sh
hinoki check --live --database sqlite://legacy.db
```

```text
note: live column legacy_note.delete cannot be a model field (collides with Model.delete); it is left to the database
10 rule(s): 0 violated, 0 unverifiable, 0 waived
```

The `note:` line is on standard error, the count on standard output. With the `default_factory` removed from `LegacyAccount.created_at` by hand, the same command exits `1`:

```text
note: live column legacy_note.delete cannot be a model field (collides with Model.delete); it is left to the database
notes/apps/legacy/models.py:14: HNK-DB-004 [violated] legacy_account.created_at has database default CURRENT_TIMESTAMP, which Hinoki never uses (it writes every column): declare default_factory=... on the field, or pass created_at on every create
  fix: declare the value on the model (default_factory=...), or pass it on every create
10 rule(s): 1 violated, 0 unverifiable, 0 waived
```

Without `--live`, `hinoki check` reports `HNK-DB-004` as `unverifiable` and opens no database.

### 2. Record the baseline

`adopt` needs the app's migrations package to exist (`app add` named it but did not create it, see [adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)): without it the command stops with `cannot import migration package 'notes.apps.legacy.migrations'`.

```sh
mkdir notes/apps/legacy/migrations
touch notes/apps/legacy/migrations/__init__.py
hinoki migrations adopt --database sqlite://legacy.db legacy
hinoki migrations plan --check --database sqlite://legacy.db legacy
```

```text
note: live column legacy_note.delete cannot be a model field (collides with Model.delete); it is left to the database
wrote the baseline of legacy: notes/apps/legacy/migrations/0001-adopted.sql
  adopted tables: legacy_account, legacy_note
  no SQL runs; `hinoki migrations apply` records it in the ledger
database: sqlite://legacy.db (from --database)
no changes
```

The `note:` and `database:` lines are on standard error. `adopt` changed no table; `plan --check` exits `0` because the baseline now records both.

### 3. Resolve the user once, scope the rows, map the errors

The files below are the project's, run in this order by the page's test. The first line of each names the file.

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/security.py
from hinoki import Access
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.resources import lookup_user

from notes.apps.legacy.models import LegacyAccount


class Tokens(ClaimsJWTAuth):
    keys = (
        JWTKey(None, "HS256", b"0123456789abcdef0123456789abcdef"),
    )  # read it from a Secret in a real application


# Caller.user is the LegacyAccount whose unique "subject" column equals the token's sub.
member = Access(
    Tokens(), permissions=["notes:use"], user=lookup_user(LegacyAccount, "subject")
)
```

`hinoki new` wrote a `notes/api.py` with a `health` route; replace the file. The `/health` probe and `/whoami-ip` are used in step 4.

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/api.py
from datetime import datetime

from hinoki import API, Caller, Public, Schema, crud, errors, http
from hinoki.resources import CrudErrors, from_user, owned_by

from notes.apps.legacy.models import LegacyAccount, LegacyNote
from notes.security import member


class Health(Schema):
    status: str


@http.get(
    "/health",
    access=Public("probed by the load balancer"),
    security_headers=False,
    request_id=False,
)
def health() -> Health:
    return Health(status="ok")


class Peer(Schema):
    scheme: str
    client: str
    host: str


class NoteOut(Schema):
    id: int
    title: str
    pinned: bool
    created_at: datetime


class NotFoundNote(errors.NotFound):
    code = "note_not_found"
    message = "No such note."


@crud(
    LegacyNote,
    path="/notes",
    read=NoteOut,
    delete=True,
    access=member,
    scope=owned_by(LegacyNote, "owner_id", key=from_user("id")),
    errors=CrudErrors(not_found=NotFoundNote),
)
class Notes(API):
    pass


class AccountOut(Schema):
    subject: str
    email: str


class Me(
    API, path="/me", access=member, tags=("account",)
):  # the class states access and tags once
    @http.get("")
    async def show(self, caller: Caller[LegacyAccount]) -> AccountOut:
        return AccountOut(subject=caller.user.subject, email=caller.user.email)


@http.get("/whoami-ip", access=Public("shows what the proxy settings produce"))
def whoami_ip(request: http.Request) -> Peer:
    client = request.client[0] if request.client else ""
    return Peer(scheme=request.scheme, client=client, host=request.host)
```

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/routes.py
from hinoki import Includable

from notes.api import Me, Notes, health, whoami_ip

routes: list[Includable] = [health, whoami_ip, Me, Notes]
```

`owner_id` is an integer, so the scope reads it from the resolved user (`key=from_user("id")`) instead of from the token's text `sub`; the plain `owned_by(LegacyNote, "owner_id")` raises `RegistrationError` on an integer column. `hinoki routes` lists what the class and the scope produce:

```text
GET     /health           public                   notes.api.health  no security headers  no request id
GET     /me               Tokens[notes:use]        notes.api.Me.show
GET     /notes            Tokens[notes:use]        notes.api.Notes.list
DELETE  /notes/{item_id}  Tokens[notes:use]        notes.api.Notes.delete
GET     /notes/{item_id}  Tokens[notes:use]        notes.api.Notes.retrieve
GET     /whoami-ip        public                   notes.api.whoami_ip
```

`hinoki routes --format json` marks `/me` with `"inherited": ["access", "tags"]`, and every generated `/notes` action runs on the Python lane with the reason `user_resolver`.

### 4. Run it

Start the server with `NOTES_DATABASE__URL=sqlite://legacy.db hinoki serve --port 18765`; the settings come from `settings.toml` of step 0. Tokens come from `Tokens().issue({"sub": "sub-alice", "scopes": ["notes:use"]})` (`$ALICE`, and `$NOBODY` for `sub-nobody`); every request below sends `Host: app.example.com`. The `curl -i` output below leaves out the `date`, `content-type`, `content-length` and `connection` headers, and the answers that follow the first one show the status line and the body only.

The legacy rows hold `2026-12-04 12:54:11`, the offset-less form SQLite's
`CURRENT_TIMESTAMP` writes. Hinoki reads this value as UTC for fields declared
as `datetime`, including when the existing SQLite column is declared
`TEXT`. The requests below show the recorded successful responses.

```text
$ curl -H "authorization: Bearer $ALICE" localhost:18765/me
{"subject":"sub-alice","email":"alice@example.test"}

$ curl -H "authorization: Bearer $ALICE" localhost:18765/notes
{"items":[{"id":1,"title":"alice one","pinned":false,"created_at":"2026-12-04T12:54:11+00:00"},{"id":2,"title":"alice two","pinned":false,"created_at":"2026-12-04T12:54:11+00:00"}],"page":1,"page_size":20,"total":2,"pages":1}

$ curl -i -H "authorization: Bearer $ALICE" localhost:18765/notes/3     # Bob's note
HTTP/1.1 404 Not Found
{"error":"note_not_found","request_id":"547d895fc6d733d20000000000000003","message":"No such note."}

$ curl -i -H "authorization: Bearer $ALICE" localhost:18765/notes/99    # no such note
HTTP/1.1 404 Not Found
{"error":"note_not_found","request_id":"547d895fc6d733d20000000000000004","message":"No such note."}

$ curl -i -H "authorization: Bearer $NOBODY" localhost:18765/me          # a valid token, no such user
HTTP/1.1 403 Forbidden
{"error":"unknown_user","request_id":"547d895fc6d733d20000000000000005","message":"No user of this application matches the credential."}
```

Bob's note and a missing one answer with the same body, and the mapped `not_found` is the class the resource named. A valid token whose subject has no row is `403 unknown_user` before any note is read.

The `/health` probe of `notes/api.py` answers without `x-frame-options`, `referrer-policy` and `x-request-id`, while an unmatched path and a wrong method keep the application's headers ([route header opt-out](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out)):

```text
$ curl -i localhost:18765/health
HTTP/1.1 200 OK
x-content-type-options: nosniff

{"status":"ok"}

$ curl -i localhost:18765/nope
HTTP/1.1 404 Not Found
x-frame-options: SAMEORIGIN
referrer-policy: same-origin
x-content-type-options: nosniff
x-request-id: 547d895fc6d733d20000000000000007

{"error":"not_found","request_id":"547d895fc6d733d20000000000000007"}

$ curl -i -X POST localhost:18765/health
HTTP/1.1 405 Method Not Allowed
allow: GET, HEAD
x-frame-options: SAMEORIGIN
referrer-policy: same-origin
x-content-type-options: nosniff
x-request-id: 547d895fc6d733d20000000000000008

{"error":"method_not_allowed","request_id":"547d895fc6d733d20000000000000008"}
```

Behind a proxy that writes `Forwarded`, `/whoami-ip` returns `request.scheme`, `request.client` and `request.host`, and sees the proxy's values from the trusted peer (here `127.0.0.1`). A header that is not valid RFC 7239 is refused, and `X-Forwarded-For` is ignored under this family:

```text
$ curl -H 'Forwarded: for=203.0.113.9;proto=https;host=app.example.com' localhost:18765/whoami-ip
{"scheme":"https","client":"203.0.113.9","host":"app.example.com"}

$ curl -i -H 'Forwarded: for=203.0.113.9:8080' localhost:18765/whoami-ip    # the port needs quotes
HTTP/1.1 400 Bad Request
{"error":"bad_forwarded","request_id":"547d895fc6d733d2000000000000000a"}

$ curl -H 'X-Forwarded-For: 203.0.113.9' localhost:18765/whoami-ip
{"scheme":"http","client":"127.0.0.1","host":"app.example.com"}
```

### What Hinoki does not do for this port

- **It never uses a database default for a column it models.** Every modelled column is written on every insert, so a default or generated value the database holds for it is ignored (a generated one is refused). A column Hinoki does not model keeps its database default: the `delete` column of `legacy_note` stayed `0` on a row created through the resource. `db introspect` renders the defaults it recognises as application defaults and leaves the rest as comments, and `HNK-DB-004` (opt-in) reports the remaining ones.
- **A key the database numbers must come from the application or the client.** Hinoki sends `LegacyNote.id` on every insert and the database cannot number it for you. A `crud(create=...)` whose create schema leaves `id` out is refused: `hinoki check` stops with `LegacyNote: no way to set required columns ['id']`. With `id: int` in the create schema the resource registers, and on SQLite `POST {"id": 10, "title": "new"}` answered `201` (an `INTEGER PRIMARY KEY` accepts the value; [rules](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults)). A key the client chooses has the costs [CRUD](https://hinoki.caspel.dev/dev/crud-scope.md#rows-owned-by-the-caller) lists, and a counter of your own can collide with the numbers the old API still hands out while both write. The resource in step 3 has no `create`. A PostgreSQL column that the database generates `ALWAYS` was not run here.
- **A column named like a model attribute is not modelled.** `delete` is omitted and has no alias; the database keeps whatever it holds, and `check --live` and `adopt` only print a note. A column whose type has no Hinoki equivalent is a comment too.
- **The baseline is for databases that already have the tables**, and `adopt` refuses MySQL and MariaDB ([migrations](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)).
- **Hinoki does not create users.** The resolver only reads the row your model names; provisioning is your code ([user resolution](https://hinoki.caspel.dev/dev/user-resolution.md)). Reading Django's sessions is not documented either ([what has no equivalent](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#what-has-no-equivalent)).
- **The profile covers none of this.** The `django-ninja` profile above shapes error bodies, JSON bytes, cookies and the declaration helpers; it does not touch access, scope, `allowed_hosts`, proxies or the database. The answers in this walk-through are Hinoki's own bodies, not the profile's: this run did not pass `profile=`.

## What has no equivalent

Each item was checked against `docs/` and `python/hinoki` when this page was written.

- **The Django admin and `ModelAdmin`.** Hinoki's admin ([admin](https://hinoki.caspel.dev/dev/admin.md), [customize](https://hinoki.caspel.dev/dev/admin-customize.md)) is a separate design with its own `ModelAdmin` class, users and per-model permissions. Django `ModelAdmin` classes, inlines, admin actions and admin templates do not port: re-declare what you need or drop it.
- **A template engine for HTML pages.** `http.HTML` sends a string you build and [email templates](https://hinoki.caspel.dev/dev/email-templates.md) are templated; read-only pages built from blocks are [`ui.Page`](https://hinoki.caspel.dev/dev/ui-pages.md), with [components](https://hinoki.caspel.dev/dev/ui-components.md) for your own markup.
- **Django forms and `ModelForm`.** Use a `Schema` with `Form[...]`.
- **`contrib.auth` users, groups and permissions for your application.** The admin's users exist for the admin ([manage users](https://hinoki.caspel.dev/dev/admin.md#manage-users)); an application defines its own providers and permissions.
- **`collectstatic` and `STATIC_ROOT`.** `http.Static` serves a directory at a prefix ([serve static files](https://hinoki.caspel.dev/dev/static-files.md)); there is no step that gathers files from apps into one directory, so point each mount at the directory you ship.
- **Request-level internationalisation** (gettext, a locale middleware, translated validation messages). The only locale support documented is per-locale email templates.
- **Sessions.** `MemorySessionStore`, `DatabaseSessionStore` (a `hinoki_sessions` table) and `RedisSessionStore` exist; there is no signed-cookie or file backend. Reading existing Django session data is not documented, so plan for users to sign in again (not verified).
- **Implicit signals.** `post_save` on any sender and third-party receivers have no counterpart: events and hooks are declared per model and handler.
- **Header and cookie parameter binding**, and their OpenAPI entries.
- **Django ORM features without a documented counterpart.** The filter lookups are exactly `exact`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `isnull`, `contains`, `startswith`, `endswith` and `iexact`; the last four ignore case ([filter operators](https://hinoki.caspel.dev/dev/queries.md#filter-operators)). [`exclude`](https://hinoki.caspel.dev/dev/queries.md#exclude-rows) exists (many-to-many keys are refused), `select_for_update` is [`for_update`](https://hinoki.caspel.dev/dev/queries-writes.md#lock-rows), and [`F` expressions](https://hinoki.caspel.dev/dev/queries-writes.md#update-with-f-expressions) only add or subtract an amount in an update. OR conditions are written with [`Q` objects](https://hinoki.caspel.dev/dev/queries.md) and totals with `acount` or [`aaggregate` and `group_by`](https://hinoki.caspel.dev/dev/queries-aggregations.md). A search of `docs/` and `python/hinoki/orm` finds no `annotate`, `values` and `values_list` (use `aproject(Schema)`), `distinct`, `get_or_create`, `update_or_create`, `union`, case-sensitive text lookups, the lookups `range`, `regex`, `year` and `date`, generic foreign keys or content types, or multi-table model inheritance (abstract models and mixins exist: [share fields](https://hinoki.caspel.dev/dev/models.md#share-fields-abstract-models-and-mixins)). Raw SQL is available ([database reference](https://hinoki.caspel.dev/dev/reference/database.md)).
- **Django's HTML 403, 404, 405 and 500 pages.** Hinoki answers its own JSON body; list each as an accepted divergence in the parity catalogue, or write the page in your own `error_formatter`.
- **Management commands that depend on Django internals.** `hinoki manage` runs the `Command` classes your application declares; `manage.py` built-ins such as `dumpdata` and `collectstatic` have no direct counterpart.

## Known divergences to expect

What `hinoki parity` typically reports on a ported ninja API, and what addresses each:

| Difference | Addressed by |
| --- | --- |
| error body shape and the 422 entries | the profile (E1, E2), or your own `error_formatter` |
| JSON spacing, escapes, datetime form, `Content-Type` charset | the profile (E3) |
| `Set-Cookie` attribute order and `expires` | the profile (E4) |
| lax request values and unknown keys | `ninja.Schema`, `ninja.FilterSet`, `Query[ninja.Schema]` (E5, E6) |
| page shape and bounds | `ninja.LimitOffset`, `ninja.crud` (E7, E8) |
| plain scalar query values such as `yes`, `on`, `5.0`, or text `5.0` for a lax `int` | not covered: take the query as `Query[ninja.Schema]`, or accept the divergence |
| `text/plain` body (`400` there, `415` here) | accept the divergence |
| Django's HTML 403, 404, 405 and 500 pages | accept the divergence, or write them in your own `error_formatter` |
| the text of the 401, 403 and other messages | the profile writes `Unauthorized`; other messages are Hinoki's |
| `limit` above 1000 on a profile list | a deliberate bound (django-ninja has none) |
| redirect `Content-Type` | accept the divergence, or set it on the `Redirect` headers |

## See also

A worked port you can run: the [Library example](https://github.com/caspel26/hinoki/tree/main/examples/ninja_port) goes from the exported document to a `hinoki parity` run.

[Import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md), [compare two servers](https://hinoki.caspel.dev/dev/parity.md), [errors](https://hinoki.caspel.dev/dev/errors.md), [cookies](https://hinoki.caspel.dev/dev/cookies.md), [pagination](https://hinoki.caspel.dev/dev/pagination.md), [settings](https://hinoki.caspel.dev/dev/settings.md), [use other libraries](https://hinoki.caspel.dev/dev/ecosystem.md).
