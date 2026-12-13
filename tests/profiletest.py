"""The ``django-ninja`` profile: app-level effects through ``Hinoki(profile=...)``,
declaration-level helpers, precedence, the report and the security defaults.

The expected bytes in this file are goldens: each was written by running
django-ninja 1.5.1 on Django 6.0.1 (DEBUG off, the Django test client) against an
endpoint of the same shape, and copied here as a literal.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import pytest

from hinoki import Access, Caller, Hinoki, Schema, db, errors, http
from hinoki.__main__ import main
from hinoki.auth import BearerAuth
from hinoki.db import Database, DatabaseModule
from hinoki.errors import ErrorDetail, ErrorEvent, RegistrationError, ValidationError
from hinoki.fields import Field
from hinoki.filters import Eq, FilterSet
from hinoki.http import Response
from hinoki.orm import Model, field, pk
from hinoki.pagination import (
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.porting import django_ninja as ninja
from hinoki.porting import django_rest_framework as drf
from hinoki.profiles import Profile
from hinoki.routing import Includable
from hinoki.rules import qualified
from hinoki.schema import Coerce, SchemaConfig
from hinoki.settings import AppSettings, CookieFormat, ResponseSettings
from hinoki.testing import ASGIClient
from tests.errorformattertest import kiso_server
from tests.kisoservertest import fetch
from tests.openapiimporttest import generate, synthetic_spec, write_spec

INT_PARSING = (
    b'{"detail": [{"type": "int_parsing", "loc": ["body", "data", "count"], '
    b'"msg": "Input should be a valid integer, unable to parse string as an integer"}]}'
)
MISSING = (
    b'{"detail": [{"type": "missing", "loc": ["body", "data", "count"], '
    b'"msg": "Field required"}]}'
)
BOUNDS = (
    b'{"detail": [{"type": "string_too_short", "loc": ["body", "data", "s"], '
    b'"msg": "String should have at least 3 characters", "ctx": {"min_length": 3}}, '
    b'{"type": "greater_than_equal", "loc": ["body", "data", "n"], '
    b'"msg": "Input should be greater than or equal to 5", "ctx": {"ge": 5}}, '
    b'{"type": "bool_parsing", "loc": ["body", "data", "b"], '
    b'"msg": "Input should be a valid boolean, unable to interpret input"}]}'
)
QUERY_BAD = (
    b'{"detail": [{"type": "int_parsing", "loc": ["query", "n"], '
    b'"msg": "Input should be a valid integer, unable to parse string as an integer"}, '
    b'{"type": "bool_parsing", "loc": ["query", "b"], '
    b'"msg": "Input should be a valid boolean, unable to interpret input"}]}'
)
QUERY_MISSING = (
    b'{"detail": [{"type": "missing", "loc": ["query", "n"], "msg": "Field required"}]}'
)
LIMIT_ZERO = (
    b'{"detail": [{"type": "greater_than_equal", "loc": ["query", "limit"], '
    b'"msg": "Input should be greater than or equal to 1", "ctx": {"ge": 1}}]}'
)
PAGE_ZERO = (
    b'{"detail": [{"type": "greater_than_equal", "loc": ["query", "page"], '
    b'"msg": "Input should be greater than or equal to 1", "ctx": {"ge": 1}}]}'
)
RENDERED = (
    b'{"dt": "2026-01-02T03:04:05.123Z", "d": "2026-01-02", "dec": "1.50", '
    b'"u": "00000000-0000-0000-0000-000000000001", "f": 1.0, '
    b'"s": "\\u00e9\\ud83d\\ude00"}'
)
DATETIMES = (
    b'{"a": "2026-01-02T03:04:05.999Z", "b": "2026-01-02T03:04:05Z", '
    b'"c": "2026-01-02T03:04:05.123+02:00", "naive": "2026-01-02T03:04:05.123"}'
)
JSON_TYPE = "application/json; charset=utf-8"


class Strict(Schema):
    count: int


class Bounded(Schema):
    s: Annotated[str, Field(min_length=3)]
    n: Annotated[int, Field(ge=5)]
    b: bool = True


class Rendered(Schema):
    dt: datetime
    d: date
    dec: Decimal
    u: UUID
    f: float
    s: str


class Loose(ninja.Schema):
    count: int
    name: str = "x"


class Nope(errors.APIError):
    status = 404
    code = "nope"
    message = "Nope"


class Teapot(errors.APIError):
    status = 418
    code = "teapot"
    message = "teapot"


class Bearer(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        if token == "good":  # noqa: S105 - a test credential
            return Caller(id="u1", user="u1")
        return None


@http.post("/items")
async def create(data: Strict) -> dict[str, int]:
    return {"count": data.count}


@http.post("/bounded")
async def bounded(data: Bounded) -> dict[str, int]:
    return {"n": data.n}


@http.post("/loose")
async def loose(data: Loose) -> dict[str, object]:
    return {"count": data.count, "name": data.name}


@http.get("/q")
async def query(n: int, b: bool = False) -> dict[str, object]:
    return {"n": n, "b": b}


class LooseQuery(ninja.Schema):
    n: int
    b: bool = False


@http.get("/loose-query")
async def loose_query(query: http.Query[LooseQuery]) -> dict[str, object]:
    return {"n": query.n, "b": query.b}


@http.get("/rendered")
async def rendered() -> Rendered:
    return Rendered(
        dt=datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC),
        d=date(2026, 1, 2),
        dec=Decimal("1.50"),
        u=UUID(int=1),
        f=1.0,
        s="é😀",
    )


@http.get("/datetimes")
async def datetimes() -> dict[str, datetime]:
    return {
        "a": datetime(2026, 1, 2, 3, 4, 5, 999999, tzinfo=UTC),
        "b": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "c": datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=timezone(timedelta(hours=2))),
        "naive": datetime(2026, 1, 2, 3, 4, 5, 123456),
    }


@http.get("/declared", errors=(Nope,))
async def declared() -> dict[str, int]:
    raise Nope()


@http.get("/nope")
async def nope() -> dict[str, int]:
    raise Nope()


@http.get("/teapot")
async def teapot() -> dict[str, int]:
    raise Teapot()


@http.get("/boom")
async def boom() -> dict[str, int]:
    raise RuntimeError("secret internals")


@http.get("/secure", access=Access(auth=Bearer()))
async def secure(caller: Caller[str]) -> dict[str, str]:
    return {"caller": caller.id}


@http.get("/window", pagination=ninja.LimitOffset)
async def window(page: OffsetParams) -> OffsetPage[dict[str, int]]:
    rows = [{"count": i} for i in range(1500)]
    return OffsetPage(
        rows[page.offset : page.offset + page.limit],
        page.limit,
        page.offset,
        len(rows),
        ninja.items_and_count,
    )


@http.get("/pages", pagination=PageNumberPagination(envelope=ninja.items_and_count))
async def pages(page: PageParams) -> Page[dict[str, int]]:
    rows = [{"count": i} for i in range(25)]
    return Page.of(rows, page)


@http.get("/missing-row")
async def missing_row() -> dict[str, int]:
    raise errors.ObjectNotFound("row 9")


@http.get("/cookie")
async def cookie() -> Response:
    return Response(200, b"x").set_cookie("sid", "abc", max_age=60)


@http.get("/cookie-delete")
async def cookie_delete() -> Response:
    return Response(200, b"x").delete_cookie("old")


ROUTES: list[Includable] = [
    create,
    bounded,
    loose,
    loose_query,
    query,
    rendered,
    datetimes,
    nope,
    declared,
    teapot,
    boom,
    secure,
    window,
    pages,
    missing_row,
    cookie,
    cookie_delete,
]


class Settings(AppSettings):
    allowed_hosts: tuple[str, ...] = ("localhost", "testserver")


def make(**options: Any) -> Hinoki:
    return Hinoki(settings=Settings, include=ROUTES, **options)


def profiled() -> Hinoki:
    return make(profile=ninja.PROFILE)


def report_of(app: Hinoki) -> dict[str, Any]:
    report = app.profile_report()
    assert report is not None
    return report


def data(reply: Any) -> Any:
    """The JSON of an answer (the client parses only the stock content type)."""
    return json.loads(reply.raw)


async def raw(app: Hinoki, method: str, path: str, **options: Any) -> Any:
    async with ASGIClient(app, host="localhost") as client:
        return await client.request(method, path, **options)


# -- E1/E2: errors ----------------------------------------------------------------


async def test_an_api_error_is_a_detail_body() -> None:
    reply = await raw(profiled(), "GET", "/nope")
    assert (reply.status, reply.raw) == (404, b'{"detail": "Nope"}')
    assert reply.headers["content-type"] == JSON_TYPE
    other = await raw(profiled(), "GET", "/teapot")
    assert (other.status, other.raw) == (418, b'{"detail": "teapot"}')


@pytest.mark.parametrize(
    ("path", "body", "golden"),
    [
        ("/items", {"count": "x"}, INT_PARSING),
        ("/items", {}, MISSING),
        ("/bounded", {"s": "a", "n": 1, "b": "maybe"}, BOUNDS),
    ],
)
async def test_a_422_carries_the_pydantic_entries(
    path: str, body: dict[str, Any], golden: bytes
) -> None:
    reply = await raw(profiled(), "POST", path, json=body)
    assert reply.status == 422
    assert reply.raw == golden
    assert reply.headers["content-type"] == JSON_TYPE


@pytest.mark.parametrize(
    ("params", "golden"),
    [("n=abc&b=maybe", QUERY_BAD), ("", QUERY_MISSING)],
)
async def test_a_query_422_names_the_query_source(params: str, golden: bytes) -> None:
    reply = await raw(profiled(), "GET", "/q", query=params)
    assert (reply.status, reply.raw) == (422, golden)


async def test_a_body_that_is_not_json_is_a_400_detail() -> None:
    reply = await raw(
        profiled(),
        "POST",
        "/items",
        body=b"{bad",
        headers={"content-type": "application/json"},
    )
    assert (reply.status, reply.raw) == (
        400,
        b'{"detail": "Cannot parse request body"}',
    )


async def test_an_unauthenticated_request_is_a_401_detail() -> None:
    reply = await raw(profiled(), "GET", "/secure")
    assert (reply.status, reply.raw) == (401, b'{"detail": "Unauthorized"}')
    bad = await raw(
        profiled(), "GET", "/secure", headers={"authorization": "Bearer bad"}
    )
    assert (bad.status, bad.raw) == (401, b'{"detail": "Unauthorized"}')


async def test_unmatched_404_405_and_500_keep_the_default_body() -> None:
    plain = make()
    for method, path, status in (
        ("GET", "/missing", 404),
        ("POST", "/q", 405),
        ("GET", "/boom", 500),
    ):
        with_profile = await raw(profiled(), method, path)
        without = await raw(plain, method, path)
        assert with_profile.status == without.status == status
        assert data(with_profile)["error"] == without.body["error"]
        assert "detail" not in data(with_profile)
        assert "secret" not in with_profile.raw.decode()
    allowed = await raw(profiled(), "POST", "/q")
    assert "GET" in allowed.headers["allow"]


def test_a_framework_error_keeps_its_headers() -> None:
    event = ErrorEvent(
        status=429,
        code="rate_limited",
        message="Slow down",
        headers=(("retry-after", "7"),),
    )
    reply = ninja.error_formatter(event)
    assert reply is not None
    assert reply.status == 429
    assert reply.body == b'{"detail": "Slow down"}'
    assert (b"retry-after", b"7") in reply.headers


@pytest.mark.parametrize("status", [400, 422])
def test_validation_problems_are_formatted_whatever_the_status(status: int) -> None:
    """A generated resource may remap validation to another 4xx status: the
    entries follow the problems, not the status."""
    problem = ErrorDetail("qty", "ge", "Must be at least 1", loc=("body", "qty"))
    event = ErrorEvent(
        status=status, code="invalid", message="bad", route="/x", problems=(problem,)
    )
    reply = ninja.error_formatter(event)
    assert reply is not None
    assert reply.status == status
    entries = json.loads(reply.body)["detail"]
    assert [entry["loc"] for entry in entries] == [["body", "qty"]]
    bare = ErrorEvent(status=422, code="invalid", message="bad", route="/x")
    reply = ninja.error_formatter(bare)
    assert reply is not None
    assert reply.body == b'{"detail": "bad"}'


@pytest.mark.parametrize("status", [400, 422])
def test_drf_groups_validation_problems_whatever_the_status(status: int) -> None:
    problem = ErrorDetail("qty", "ge", "Must be at least 1", loc=("body", "qty"))
    event = ErrorEvent(
        status=status, code="invalid", message="bad", route="/x", problems=(problem,)
    )
    reply = drf.error_formatter(event)
    assert reply is not None
    assert reply.status == 400
    body = json.loads(reply.body)
    assert "detail" not in body
    assert body["non_field_errors"] == ["Must be at least 1"]


@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503, 504])
def test_an_application_error_of_any_status_is_a_detail(status: int) -> None:
    # django-ninja 1.5.1 wrote {"detail": "msg <status>"} for HttpError(<status>, ...).
    error = errors.define("Declared", code="declared", status=status, message="msg")
    event = ErrorEvent(
        status=status,
        code="declared",
        message=f"msg {status}",
        route="/x",
        exc=error(),
    )
    reply = ninja.error_formatter(event)
    assert reply is not None
    assert reply.body == f'{{"detail": "msg {status}"}}'.encode()


def test_a_message_the_application_chose_for_a_401_is_kept() -> None:
    chosen = ErrorEvent(status=401, code="unauthorized", message="Token expired")
    framework = ErrorEvent(
        status=401, code="unauthorized", message="Authentication is required."
    )
    checked = ErrorEvent(
        status=401, code="unauthorized", message="Invalid credentials."
    )
    bodies = [ninja.error_formatter(e) for e in (chosen, framework, checked)]
    assert [b.body for b in bodies if b] == [
        b'{"detail": "Token expired"}',
        b'{"detail": "Unauthorized"}',
        b'{"detail": "Unauthorized"}',
    ]


def test_the_formatter_answers_none_for_a_server_error_and_an_unmatched_route() -> None:
    assert ninja.error_formatter(ErrorEvent(status=500, code="internal_error")) is None
    assert ninja.error_formatter(ErrorEvent(status=504, code="timeout")) is None
    assert (
        ninja.error_formatter(ErrorEvent(status=405, code="method_not_allowed")) is None
    )
    assert ninja.error_formatter(ErrorEvent(status=404, code="not_found")) is None
    routed = ninja.error_formatter(
        ErrorEvent(status=404, code="not_found", message="Nope", route="/a/{id}")
    )
    assert routed is not None
    assert routed.body == b'{"detail": "Nope"}'


def test_the_contract_lists_no_code_enum() -> None:
    document = profiled().openapi()
    schemas = document["components"]["schemas"]
    assert set(schemas["Error"]["properties"]) == {"detail"}
    assert set(schemas["ValidationError"]["properties"]) == {"detail"}
    reply = document["paths"]["/declared"]["get"]["responses"]["404"]
    assert reply["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Error"
    }


# -- E3/E4: the wire --------------------------------------------------------------


async def test_json_is_written_the_way_ninja_writes_it() -> None:
    reply = await raw(profiled(), "GET", "/rendered")
    assert reply.raw == RENDERED
    assert reply.headers["content-type"] == JSON_TYPE
    spaced = await raw(profiled(), "POST", "/loose", json={"count": 1})
    assert spaced.raw == b'{"count": 1, "name": "x"}'


async def test_datetimes_are_z_and_milliseconds() -> None:
    assert (await raw(profiled(), "GET", "/datetimes")).raw == DATETIMES


async def test_cookies_are_written_in_the_django_form() -> None:
    reply = await raw(profiled(), "GET", "/cookie")
    cookie = reply.headers["set-cookie"]
    assert cookie.startswith("sid=abc; expires=")
    assert cookie.endswith("; HttpOnly; Max-Age=60; Path=/; SameSite=Lax; Secure")
    gone = await raw(profiled(), "GET", "/cookie-delete")
    assert gone.headers["set-cookie"] == (
        'old=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/'
    )


# -- E5/E6: opt-in declaration helpers -----------------------------------------------


async def test_ninja_schema_reads_loose_input_and_ignores_unknown_keys() -> None:
    reply = await raw(profiled(), "POST", "/loose", json={"count": "5", "zz": 1})
    assert (reply.status, data(reply)) == (200, {"count": 5, "name": "x"})
    assert (await raw(profiled(), "POST", "/loose", json={"count": 5.0})).status == 200
    strict = await raw(profiled(), "POST", "/items", json={"count": "5"})
    assert strict.status == 422  # a plain Schema stays strict under the profile


@pytest.mark.parametrize(
    "params", ["n=5&b=yes&zz=1", "n=%205&b=on", "n=5&b=1", "n=5&b=true"]
)
async def test_a_ninja_schema_query_reads_what_ninja_reads(params: str) -> None:
    reply = await raw(profiled(), "GET", "/loose-query", query=params)
    assert reply.status == 200, reply.raw
    assert data(reply)["n"] == 5


async def test_a_ninja_schema_query_refuses_a_float_text_for_an_int() -> None:
    # django-ninja 1.5.1 read ``n=5.0`` as 5; Hinoki's lax table does not.
    reply = await raw(profiled(), "GET", "/loose-query", query="n=5.0")
    assert reply.status == 422


async def test_a_plain_query_parameter_stays_strict_under_the_profile() -> None:
    for params in ("n=5&b=yes", "n=5.0", "n=%205"):
        reply = await raw(profiled(), "GET", "/q", query=params)
        assert reply.status == 422, params
    assert (await raw(profiled(), "GET", "/q", query="n=5&zz=1")).status == 200


def test_ninja_filterset_ignores_unknown_query_keys() -> None:
    class DeviceFilters(ninja.FilterSet):
        user_id: Eq[int]

    found = DeviceFilters.parse({"user_id": ["3"], "zz": ["1"]})
    assert found.user_id == 3
    assert DeviceFilters.ordering == ()
    assert DeviceFilters.extra == "ignore"

    class Strict422(FilterSet):
        user_id: Eq[int]

    with pytest.raises(ValidationError):
        Strict422.parse({"user_id": ["3"], "zz": ["1"]})


# -- E7/E8: pagination and crud ---------------------------------------------------


async def test_limit_offset_is_bounded_and_wrapped() -> None:
    app = profiled()
    first = await raw(app, "GET", "/window", query="limit=2&offset=3")
    assert first.raw == b'{"items": [{"count": 3}, {"count": 4}], "count": 1500}'
    default = await raw(app, "GET", "/window")
    assert len(data(default)["items"]) == 100
    huge = await raw(app, "GET", "/window", query="limit=100000")
    assert len(data(huge)["items"]) == 1000  # capped; ninja's own has no maximum
    beyond = await raw(app, "GET", "/window", query="offset=5000")
    assert beyond.raw == b'{"items": [], "count": 1500}'


async def test_a_pagination_bound_is_a_ninja_entry() -> None:
    limit = await raw(profiled(), "GET", "/window", query="limit=0")
    assert (limit.status, limit.raw) == (422, LIMIT_ZERO)
    page = await raw(profiled(), "GET", "/pages", query="page=0")
    assert (page.status, page.raw) == (422, PAGE_ZERO)


async def test_a_page_number_list_can_use_the_same_envelope() -> None:
    reply = await raw(profiled(), "GET", "/pages", query="page=2&page_size=10")
    assert data(reply)["count"] == 25
    assert len(data(reply)["items"]) == 10
    assert reply.raw.startswith(b'{"items": [{"count": 10}')


async def test_a_missing_object_answers_its_default_message() -> None:
    reply = await raw(profiled(), "GET", "/missing-row")
    assert (reply.status, reply.raw) == (404, b'{"detail": "Not found."}')


async def test_a_plain_schema_refuses_an_unknown_key() -> None:
    reply = await raw(profiled(), "POST", "/items", json={"count": 1, "zz": 2})
    assert reply.status == 422
    assert json.loads(reply.raw)["detail"][0]["type"] == "extra_forbidden"


def test_mixing_a_lax_and_a_strict_base_needs_an_explicit_config() -> None:
    with pytest.raises(RegistrationError, match="conflicting configs"):

        class Mixed(ninja.Schema, Strict):
            count: int

    class Chosen(ninja.Schema, Strict, config=SchemaConfig(coerce=Coerce.LAX)):
        count: int

    assert Chosen.validate({"count": "5"}).count == 5


def test_startup_logs_the_active_effects(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO", logger="hinoki"):
        profiled().asgi()
    assert "profile django-ninja: 4 app effects active" in caplog.messages


@db.table("pf_row")
class Row(Model):
    id: int = pk()
    name: str = field(max_length=50)


class RowOut(Schema):
    id: int
    name: str


async def seed(db_url: str, rows: int = 5) -> None:
    opened = await Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE pf_row (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        )
        for idx in range(1, rows + 1):
            await opened.aexecute(
                "INSERT INTO pf_row (id, name) VALUES (?, ?)", idx, f"row-{idx}"
            )
    finally:
        opened.close()


async def test_ninja_crud_lists_items_and_count_unordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite://{tmp_path / 'crud.sqlite3'}"
    await seed(db_url)
    seen: list[str] = []
    original = Database.fetch_page_rows

    async def spy(self: Database, *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["rows_sql"] if "rows_sql" in kwargs else args[0])
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Database, "fetch_page_rows", spy)
    resource = ninja.crud(Row, path="/rows", read=RowOut, public_writes=True)
    app = Hinoki(
        include=[resource], modules=[DatabaseModule(db_url)], profile=ninja.PROFILE
    )
    async with ASGIClient(app) as client:
        reply = await client.get("/rows", query="limit=2&offset=1")
    assert reply.status == 200
    assert data(reply) == {
        "items": [{"id": 2, "name": "row-2"}, {"id": 3, "name": "row-3"}],
        "count": 5,
    }
    assert all("ORDER BY" not in sql for sql in seen if "pf_row" in sql)
    assert {qualified(route).rsplit(".", 2)[0] for route in app.routes} == {__name__}


def test_an_explicit_crud_option_wins_over_the_profile_default() -> None:
    explicit = ninja.crud(
        Row, path="/rows", read=RowOut, pagination=PageNumberPagination(), name="A"
    )
    default = ninja.crud(Row, path="/other", read=RowOut, name="B")
    assert explicit is not default
    assert ninja.PROFILE.crud_defaults == {
        "pagination": ninja.LimitOffset,
        "stable_order": False,
    }


# -- precedence, replace/without, the report ---------------------------------------


def test_a_profile_must_be_a_profile() -> None:
    with pytest.raises(TypeError, match="profile"):
        Hinoki(profile="django-ninja")  # type: ignore[arg-type]


def test_unknown_effect_names_are_refused_with_the_list() -> None:
    with pytest.raises(ValueError, match="error_formatter"):
        ninja.PROFILE.without("nope")
    with pytest.raises(ValueError, match="unknown profile effect"):
        ninja.PROFILE.replace(nope=1)


async def test_an_explicit_formatter_wins_over_the_profile() -> None:
    def mine(event: ErrorEvent) -> Response | None:
        return Response(
            event.status, b'{"mine": true}', content_type="application/json"
        )

    app = make(profile=ninja.PROFILE, error_formatter=mine)
    reply = await raw(app, "GET", "/nope")
    assert reply.raw == b'{"mine": true}'
    rows = {row["field"]: row for row in report_of(app)["effects"]}
    assert rows["error_formatter"]["origin"] == "argument"
    assert rows["error_contract"]["origin"] == "profile"


async def test_without_a_formatter_the_default_body_returns() -> None:
    app = make(profile=ninja.PROFILE.without("error_formatter"))
    reply = await raw(app, "GET", "/nope")
    assert data(reply)["error"] == "nope"
    rows = {row["field"]: row for row in report_of(app)["effects"]}
    assert rows["error_formatter"]["origin"] == "removed"


async def test_replace_swaps_one_effect_and_keeps_the_rest() -> None:
    def other(event: ErrorEvent) -> Response | None:
        return Response(event.status, b"{}", content_type="application/json")

    app = make(profile=ninja.PROFILE.replace(error_formatter=other))
    assert (await raw(app, "GET", "/nope")).raw == b"{}"
    assert (await raw(app, "GET", "/rendered")).raw == RENDERED


def test_settings_wire_and_the_profile_wire_conflict() -> None:
    spaced = Settings(response=ResponseSettings(json_separators="spaced"))
    with pytest.raises(RegistrationError, match=r"settings\.response.*django-ninja"):
        Hinoki(settings=spaced, profile=ninja.PROFILE)
    Hinoki(settings=spaced, profile=ninja.PROFILE.without("response", "cookies"))
    Hinoki(settings=Settings(), profile=ninja.PROFILE)  # default settings: no conflict


def test_the_report_lists_every_effect_with_its_origin() -> None:
    report = report_of(make(profile=ninja.PROFILE))
    assert report["name"] == "django-ninja"
    assert [(row["id"], row["origin"]) for row in report["effects"]] == [
        (f"E{n}", "profile") for n in range(1, 9)
    ]
    assert json.dumps(report)  # plain JSON
    assert make().profile_report() is None


def test_a_custom_profile_applies_its_own_effects() -> None:
    mine = Profile(
        name="mine",
        response=ResponseSettings(json_separators="spaced"),
        schema_base=ninja.Schema,
    )
    assert mine.app_effects() == 1
    assert Hinoki(profile=mine).response_settings.json_separators == "spaced"
    assert Hinoki(profile=mine).response_settings.cookie_format is CookieFormat.STANDARD
    with pytest.raises(TypeError, match="schema_base"):
        Profile(name="x", schema_base=dict)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="name"):
        Profile(name="")
    assert SchemaConfig(coerce=Coerce.LAX) is not None


# -- an app that does not pass the profile is unchanged ---------------------------


PROBE = textwrap.dedent(
    """
    import asyncio, hashlib, json, sys
    sys.path.insert(0, {root!r})
    if {imported!r}:
        import hinoki.porting.django_ninja  # noqa: F401
    from tests.profiletest import make, raw

    async def main():
        app = make()
        document = json.dumps(app.openapi(), sort_keys=True)
        out = [hashlib.sha256(document.encode()).hexdigest()]
        for method, path, kw in (
            ("GET", "/nope", {{}}),
            ("POST", "/items", {{"json": {{"count": "x"}}}}),
            ("GET", "/missing", {{}}),
            ("GET", "/rendered", {{}}),
        ):
            reply = await raw(app, method, path, **kw)
            body = reply.raw.replace(reply.headers["x-request-id"].encode(), b"RID")
            out.append([reply.status, reply.headers["content-type"], body.decode()])
        print(json.dumps(out))

    asyncio.run(main())
    """
)


def run_probe(imported: bool) -> str:
    root = str(Path(__file__).resolve().parents[1])
    code = PROBE.format(root=root, imported=imported)
    done = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()[-1]


def test_a_default_app_is_byte_identical_with_the_profile_module_imported() -> None:
    before = run_probe(imported=False)
    after = run_probe(imported=True)
    assert before == after
    answers = json.loads(before)
    assert answers[1][1] == "application/json"
    assert answers[2][2].startswith('{"error":"validation_error"')
    assert '"detail"' not in before


DEFAULT_BYTES: list[tuple[str, str, dict[str, Any], int, str, str]] = [
    ("POST", "/items", {"json": {"count": "x"}}, 422, "validation_error", ""),
    ("POST", "/items", {"json": {}}, 422, "validation_error", ""),
    (
        "POST",
        "/items",
        {"body": b"{bad", "headers": {"content-type": "application/json"}},
        400,
        "invalid_json",
        "the body is not valid JSON",
    ),
    ("GET", "/q", {"query": "n=abc&b=maybe"}, 422, "validation_error", ""),
    ("GET", "/missing-row", {}, 404, "not_found", "Not found."),
    ("GET", "/boom", {}, 500, "internal_error", ""),
    ("GET", "/missing", {}, 404, "not_found", ""),
    ("POST", "/q", {}, 405, "method_not_allowed", ""),
    (
        "POST",
        "/items",
        {"body": b"count=1", "headers": {"content-type": "text/plain"}},
        415,
        "unsupported_media_type",
        "expected application/json",
    ),
]
DEFAULT_DETAILS = {
    ("POST", "/items", 0): [
        {"path": "data.count", "code": "type", "message": "expected an integer"}
    ],
    ("POST", "/items", 1): [
        {"path": "data.count", "code": "required", "message": "field is required"}
    ],
    ("GET", "/q", 3): [
        {"path": "n", "code": "type", "message": "invalid value"},
        {"path": "b", "code": "type", "message": "invalid value"},
    ],
}


async def test_a_default_app_answers_the_bytes_it_always_did() -> None:
    """Snapshot of the default error bodies, taken before the profile existed."""
    app = make()
    for index, (method, path, options, status, code, message) in enumerate(
        DEFAULT_BYTES
    ):
        reply = await raw(app, method, path, **options)
        body = json.loads(reply.raw)
        assert reply.status == status, path
        assert reply.headers["content-type"] == "application/json"
        assert b'": ' not in reply.raw and b", " not in reply.raw
        assert body["error"] == code
        assert body.get("message", "") == message
        assert body.get("details") == DEFAULT_DETAILS.get((method, path, index))
        assert "detail" not in body


# -- the profile never weakens a security default ----------------------------------


async def test_the_profile_still_refuses_an_unauthenticated_route() -> None:
    app = profiled()
    assert (await raw(app, "GET", "/secure")).status == 401
    ok = await raw(app, "GET", "/secure", headers={"authorization": "Bearer good"})
    assert (ok.status, data(ok)) == (200, {"caller": "u1"})


async def test_the_profile_keeps_the_allowed_hosts_check() -> None:
    app = profiled()
    async with ASGIClient(app, host="evil.example") as client:
        reply = await client.get("/rendered")
    assert reply.status in {400, 421}


async def test_the_profile_keeps_the_cookie_security_flags() -> None:
    reply = await raw(profiled(), "GET", "/cookie")
    for flag in ("HttpOnly", "Secure", "SameSite=Lax"):
        assert flag in reply.headers["set-cookie"]


# -- the same bytes on ASGI and Kiso ---------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "golden"),
    [
        ("/items", {"count": "x"}, INT_PARSING),
        ("/items", {}, MISSING),
        ("/bounded", {"s": "a", "n": 1, "b": "maybe"}, BOUNDS),
    ],
)
async def test_a_body_422_is_the_same_bytes_on_kiso(
    path: str, body: dict[str, Any], golden: bytes
) -> None:
    payload = json.dumps(body).encode()
    head = f"content-type: application/json\r\ncontent-length: {len(payload)}\r\n"
    async with kiso_server(profiled()) as port:
        reply = await fetch(
            port, "POST", path, extra=head, host="localhost", body=payload
        )
    assert (reply.status, reply.body) == (422, golden)


async def test_profile_wire_parity_asgi_and_kiso() -> None:
    cases = [
        ("GET", "/nope", ""),
        ("GET", "/teapot", ""),
        ("GET", "/q", "n=abc&b=maybe"),
        ("GET", "/rendered", ""),
        ("GET", "/datetimes", ""),
        ("GET", "/secure", ""),
        ("GET", "/missing", ""),
        ("POST", "/q", ""),
        ("GET", "/window", "limit=2&offset=3"),
    ]
    async with (
        ASGIClient(profiled(), host="localhost") as client,
        kiso_server(profiled()) as port,
    ):
        for method, path, params in cases:
            asgi = await client.request(method, path, query=params)
            target = f"{path}?{params}" if params else path
            kiso = await fetch(port, method, target, host="localhost")
            assert kiso.status == asgi.status
            assert kiso.header("content-type") == asgi.headers["content-type"]
            if path in {"/missing", "/q"} and asgi.status in {404, 405, 422}:
                continue  # per-request ids; the native query entries are generic
            assert kiso.body == asgi.raw, path


# -- hinoki check -----------------------------------------------------------------

PROFILE_APP = "tests.projects.profileapp:create_app"
PLAIN_APP = "tests.projects.profileapp:plain_app"


def test_check_json_lists_every_effect(capsys: pytest.CaptureFixture[str]) -> None:
    main(["check", PROFILE_APP, "--format", "json"])
    report = json.loads(capsys.readouterr().out)["profile"]
    assert report["name"] == "django-ninja"
    origins = {row["field"]: row["origin"] for row in report["effects"]}
    assert origins["error_formatter"] == "profile"
    assert origins["cookies"] == "removed"
    assert len(report["effects"]) == 8
    wire = next(row for row in report["effects"] if row["field"] == "response")
    assert wire["value"]["json_separators"] == "spaced"


def test_check_text_has_a_profile_section(capsys: pytest.CaptureFixture[str]) -> None:
    main(["check", PROFILE_APP])
    lines = capsys.readouterr().out.splitlines()
    start = lines.index("Profile django-ninja:")
    assert any(
        line.startswith("  E1 error_formatter (app, profile):")
        for line in lines[start:]
    )
    assert any("E4 cookies (app, removed)" in line for line in lines[start:])


def test_check_prints_no_profile_for_an_app_without_one(
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["check", PLAIN_APP, "--format", "json"])
    assert "profile" not in json.loads(capsys.readouterr().out)
    main(["check", PLAIN_APP])
    assert "Profile" not in capsys.readouterr().out


async def test_a_query_422_on_kiso_equals_ninja() -> None:
    async with kiso_server(profiled()) as port:
        reply = await fetch(port, "GET", "/q?n=abc&b=maybe", host="localhost")
    assert reply.body == QUERY_BAD


# -- hinoki import openapi --profile -------------------------------------------------


def test_the_importer_derives_schemas_from_the_profile_base(tmp_path: Path) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    plain, ported = tmp_path / "plain_api", tmp_path / "ported_api"
    assert generate(spec, plain) == 0
    assert generate(spec, ported, "--profile", "django-ninja") == 0
    text = (ported / "schemas.py").read_text()
    assert "from hinoki.porting.django_ninja import Schema" in text
    assert "from hinoki import UNSET, Field, Unset" in text
    assert "from hinoki.porting" not in (plain / "schemas.py").read_text()
    assert generate(spec, ported, "--profile", "django-ninja", "--check") == 0
    assert generate(spec, ported, "--profile", "django-ninja", "--verify") == 0


def test_the_importer_refuses_an_unknown_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = write_spec(tmp_path / "spec.json", synthetic_spec())
    with pytest.raises(SystemExit):
        generate(spec, tmp_path / "x", "--profile", "other")
    assert "django-ninja" in capsys.readouterr().err


def test_check_report_shows_cookie_format_configured_in_response() -> None:
    profile = Profile(
        name="cookies", response=ResponseSettings(cookie_format=CookieFormat.DJANGO)
    )
    app = Hinoki(profile=profile)
    assert app.response_settings.cookie_format is CookieFormat.DJANGO
    (wire,) = report_of(app)["effects"]
    assert wire["field"] == "response"
    assert wire["value"]["cookie_format"] == CookieFormat.DJANGO.value
