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
| `request.session` | `SessionModule` with `MemorySessionStore` or `DatabaseSessionStore` | [sessions](https://hinoki.caspel.dev/dev/sessions.md) |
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
3. **Adopt the schema.** `hinoki db introspect --output models.py` prints models for the tables (read-only), you keep them in an app, then `hinoki migrations adopt APP` records the existing database as that app's baseline without changing it, and `hinoki check --live` reports any drift between the models and the database ([migrations](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)). A foreign key without `ON DELETE` can be enforced in Python with `foreign_key(..., enforce="python")`.
4. **Generate the routes.** `hinoki import openapi spec.json --output src/legacy_api --profile django-ninja` writes schemas that derive from `ninja.Schema`, an `errors.define` catalogue, security provider stubs that fail closed, and one `RouteGroup` per tag whose handlers raise `NotImplementedError`. `--check` and `--verify` keep a re-run honest ([import](https://hinoki.caspel.dev/dev/import-openapi.md)).
5. **Wire the application** with `Hinoki(profile=ninja.PROFILE)` and, if the old API used its own error envelope, an `error_formatter` of your own (an explicit argument wins over the profile).
6. **Implement the handlers**, security providers first. Replace `request.auth` with a `Caller` parameter, `Header[...]` and `Cookie[...]` with `request: Request`, signals with explicit events, and implicit public endpoints with `access=Public("reason")` ([authentication](https://hinoki.caspel.dev/dev/authentication.md)). Cache with `settings.CacheSettings`, and `ValueRecord` or `HashRecord` for single keys ([cache](https://hinoki.caspel.dev/dev/cache.md)).
7. **Compare the two servers.** `hinoki parity init --from-openapi spec.json --output parity.toml`, add cases that carry credentials as `{ env = ... }`, then `hinoki parity run parity.toml --ref OLD_URL --cand NEW_URL`. Record each accepted difference as a `[[divergence]]` with a reason; a listed difference that disappears exits `1` as `fixed` ([parity](https://hinoki.caspel.dev/dev/parity.md)).
8. **Switch traffic one route group at a time** when the parity run is clean. Do not let both servers write the same database at once without a plan for it.

## What has no equivalent

Each item was checked against `docs/` and `python/hinoki` when this page was written.

- **The Django admin and `ModelAdmin`.** Hinoki's admin ([admin](https://hinoki.caspel.dev/dev/admin.md), [customize](https://hinoki.caspel.dev/dev/admin-customize.md)) is a separate design with its own `ModelAdmin` class, users and per-model permissions. Django `ModelAdmin` classes, inlines, admin actions and admin templates do not port: re-declare what you need or drop it.
- **A template engine for HTML pages.** `http.HTML` sends a string you build; only [email templates](https://hinoki.caspel.dev/dev/email-templates.md) are templated.
- **Django forms and `ModelForm`.** Use a `Schema` with `Form[...]`.
- **`contrib.auth` users, groups and permissions for your application.** The admin's users exist for the admin ([manage users](https://hinoki.caspel.dev/dev/admin.md#manage-users)); an application defines its own providers and permissions.
- **Static files.** No static-file serving is documented.
- **Request-level internationalisation** (gettext, a locale middleware, translated validation messages). The only locale support documented is per-locale email templates.
- **Sessions.** Only `MemorySessionStore` and `DatabaseSessionStore` (a `hinoki_sessions` table) exist; there is no signed-cookie, cache or file backend. Reading existing Django session data is not documented, so plan for users to sign in again (not verified).
- **Implicit signals.** `post_save` on any sender and third-party receivers have no counterpart: events and hooks are declared per model and handler.
- **Header and cookie parameter binding**, and their OpenAPI entries.
- **Django ORM features without a documented counterpart.** The filter lookups are exactly `exact`, `ne`, `gt`, `gte`, `lt`, `lte`, `in`, `not_in`, `isnull` and `contains` ([filter operators](https://hinoki.caspel.dev/dev/queries.md#filter-operators)). [`exclude`](https://hinoki.caspel.dev/dev/queries.md#exclude-rows) exists (many-to-many keys are refused), `select_for_update` is [`for_update`](https://hinoki.caspel.dev/dev/queries.md#lock-rows), and [`F` expressions](https://hinoki.caspel.dev/dev/queries.md#update-with-f-expressions) only add or subtract an amount in an update. A search of `docs/` and `python/hinoki/orm` finds no `Q` objects or OR conditions, `annotate`, `aggregate` (only `acount`), `values` and `values_list` (use `aproject(Schema)`), `distinct`, `get_or_create`, `update_or_create`, `union`, the lookups `iexact`, `startswith`, `endswith`, `range`, `regex`, `year` and `date`, generic foreign keys or content types, or multi-table model inheritance (abstract models and mixins exist: [share fields](https://hinoki.caspel.dev/dev/models.md#share-fields-abstract-models-and-mixins)). Raw SQL is available ([database reference](https://hinoki.caspel.dev/dev/reference/database.md)).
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

[Import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md), [compare two servers](https://hinoki.caspel.dev/dev/parity.md), [errors](https://hinoki.caspel.dev/dev/errors.md), [cookies](https://hinoki.caspel.dev/dev/cookies.md), [pagination](https://hinoki.caspel.dev/dev/pagination.md), [settings](https://hinoki.caspel.dev/dev/settings.md), [use other libraries](https://hinoki.caspel.dev/dev/ecosystem.md).
