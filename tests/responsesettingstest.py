"""The byte form of JSON answers: the defaults never move, and every wire option
changes the same bytes on every path that writes JSON."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, time
from pathlib import Path

import pytest

from hinoki import API, Access, Caller, Hinoki, core, http
from hinoki.cli.routes import lanes_of
from hinoki.db import DatabaseModule
from hinoki.errors import ErrorEvent
from hinoki.http import Response as HandlerResponse
from hinoki.renderers import JSONRenderer, is_default_json_renderer, is_native_renderer
from hinoki.routing import Includable
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import (
    AppSettings,
    ExecutionSettings,
    ResponseSettings,
    SettingsError,
)
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch
from tests.providers import TokenAuth
from tests.responsesettingsapp import (
    MICRO,
    NAIVE,
    build_app,
    create_gadgets,
    gone,
    rows,
    typed,
)

REQUEST_ID = re.compile(rb'("request_id":\s*")[0-9a-f]{32}(")')
Answer = tuple[int, str | None, bytes]

PATHS = (
    "/stamps",
    "/dict",
    "/rows",
    "/typed?n=x",
    "/typed?n=3",
    "/gone",
    "/nothing",
    "/nope",
    "/gadgets",
    "/projected",
    "/projected-list",
    "/enveloped",
    "/enveloped-page",
    "/narrowed",
    "/offset",
    "/cursor",
)
JSON = "application/json"
GADGET_ITEMS = (
    b'{"id":1,"name":"caf\xc3\xa9","seen_at":"2026-01-02T03:04:05.678901+00:00"},'
    b'{"id":2,"name":"two","seen_at":"2026-03-04T05:06:07+00:00"}'
)
PAGE_TAIL = b'"page":1,"page_size":20,"total":2,"pages":1}'

# What a default-configured application sent before ResponseSettings grew its JSON
# options (taken from the tree before that change): compact separators,
# "+00:00", microseconds, "application/json".
DEFAULT_ANSWERS: dict[str, Answer] = {
    "/stamps": (
        200,
        JSON,
        b'[{"name":"caf\xc3\xa9","at":"2026-01-02T03:04:05.678901+00:00",'
        b'"local":"2026-01-02T05:04:05.678901+02:00",'
        b'"sub_milli":"2026-01-02T03:04:05.000123+00:00",'
        b'"whole":"2026-01-02T03:04:05+00:00","maybe":null}]',
    ),
    "/dict": (
        200,
        JSON,
        b'{"b":1,"a":[1,2.5,null,true],"nested":{"k":"v",'
        b'"naive":"2026-01-02T03:04:05.678901","clock":"01:02:03.456789"},'
        b'"when":"2026-01-02T03:04:05.678901+00:00","e":[],"o":{}}',
    ),
    "/rows": (
        200,
        JSON,
        b'[{"id":1,"name":"uno","ok":true},{"id":2,"name":"due","ok":false}]',
    ),
    "/typed?n=x": (
        422,
        JSON,
        b'{"error":"validation_error","request_id":"<id>","details":'
        b'[{"path":"n","code":"type","message":"invalid value"}]}',
    ),
    "/typed?n=3": (200, JSON, b'{"n":3}'),
    "/gone": (
        404,
        JSON,
        b'{"error":"gone","request_id":"<id>","message":"no such thing \xc3\xa9",'
        b'"details":[{"k":"v"}]}',
    ),
    "/nothing": (204, None, b""),
    "/nope": (404, JSON, b'{"error":"not_found","request_id":"<id>"}'),
    "/gadgets": (200, JSON, b'{"items":[' + GADGET_ITEMS + b"]," + PAGE_TAIL),
    "/projected": (200, JSON, b'{"items":[' + GADGET_ITEMS + b"]," + PAGE_TAIL),
    "/projected-list": (200, JSON, b"[" + GADGET_ITEMS + b"]"),
    "/enveloped": (200, JSON, b'{"items":[' + GADGET_ITEMS + b'],"count":2}'),
    "/enveloped-page": (200, JSON, b'{"items":[' + GADGET_ITEMS + b'],"count":2}'),
    "/narrowed": (200, JSON, b'[{"at":"2026-01-02T03:04:05.678901+00:00"}]'),
    "/offset": (
        200,
        JSON,
        b'{"items":[{"at":"2026-01-02T03:04:05.678901+00:00"}],'
        b'"limit":10,"offset":0,"total":1}',
    ),
    "/cursor": (
        200,
        JSON,
        b'{"items":[{"at":"2026-01-02T03:04:05.678901+00:00"}],'
        b'"next":null,"previous":null,"page_size":10}',
    ),
}

# The same answers as Django 6.0.1 and django-ninja 1.5.1 write them (a
# ``NinjaJSONEncoder`` through ``json.dumps`` with its defaults, the content
# type ninja sends): copied from a run of those packages on the same values.
DJANGO = ResponseSettings(
    datetime_utc="Z",
    datetime_precision="ms",
    json_separators="spaced",
    ensure_ascii=True,
    json_charset=True,
)
NINJA_JSON = "application/json; charset=utf-8"
NINJA_ITEMS = (
    b'{"id": 1, "name": "caf\\u00e9", "seen_at": "2026-01-02T03:04:05.678Z"}, '
    b'{"id": 2, "name": "two", "seen_at": "2026-03-04T05:06:07Z"}'
)
NINJA_PAGE_TAIL = b'"page": 1, "page_size": 20, "total": 2, "pages": 1}'
NINJA_ANSWERS: dict[str, Answer] = {
    "/stamps": (
        200,
        NINJA_JSON,
        b'[{"name": "caf\\u00e9", "at": "2026-01-02T03:04:05.678Z", '
        b'"local": "2026-01-02T05:04:05.678+02:00", '
        b'"sub_milli": "2026-01-02T03:04:05.000Z", '
        b'"whole": "2026-01-02T03:04:05Z", "maybe": null}]',
    ),
    "/dict": (
        200,
        NINJA_JSON,
        b'{"b": 1, "a": [1, 2.5, null, true], "nested": {"k": "v", '
        b'"naive": "2026-01-02T03:04:05.678", "clock": "01:02:03.456"}, '
        b'"when": "2026-01-02T03:04:05.678Z", "e": [], "o": {}}',
    ),
    "/rows": (
        200,
        NINJA_JSON,
        b'[{"id": 1, "name": "uno", "ok": true}, '
        b'{"id": 2, "name": "due", "ok": false}]',
    ),
    "/typed?n=3": (200, NINJA_JSON, b'{"n": 3}'),
    "/gadgets": (
        200,
        NINJA_JSON,
        b'{"items": [' + NINJA_ITEMS + b"], " + NINJA_PAGE_TAIL,
    ),
    "/projected": (
        200,
        NINJA_JSON,
        b'{"items": [' + NINJA_ITEMS + b"], " + NINJA_PAGE_TAIL,
    ),
    "/projected-list": (200, NINJA_JSON, b"[" + NINJA_ITEMS + b"]"),
    "/enveloped": (200, NINJA_JSON, b'{"items": [' + NINJA_ITEMS + b'], "count": 2}'),
    "/enveloped-page": (
        200,
        NINJA_JSON,
        b'{"items": [' + NINJA_ITEMS + b'], "count": 2}',
    ),
    "/narrowed": (200, NINJA_JSON, b'[{"at": "2026-01-02T03:04:05.678Z"}]'),
    "/offset": (
        200,
        NINJA_JSON,
        b'{"items": [{"at": "2026-01-02T03:04:05.678Z"}], '
        b'"limit": 10, "offset": 0, "total": 1}',
    ),
    "/cursor": (
        200,
        NINJA_JSON,
        b'{"items": [{"at": "2026-01-02T03:04:05.678Z"}], '
        b'"next": null, "previous": null, "page_size": 10}',
    ),
}


def as_json_dumps(body: bytes) -> bytes:
    """An error body the way ``json.dumps`` (Django's default) writes it."""
    return json.dumps(json.loads(body)).encode()


def settled(body: bytes) -> bytes:
    return REQUEST_ID.sub(rb"\1<id>\2", body)


async def over_asgi(app: Hinoki) -> dict[str, Answer]:
    answers: dict[str, Answer] = {}
    async with ASGIClient(app, host="localhost") as client:
        for target in PATHS:
            path, _, query = target.partition("?")
            reply = await client.get(path, query=query)
            answers[target] = (
                reply.status,
                reply.headers.get("content-type"),
                settled(reply.raw),
            )
    return answers


@asynccontextmanager
async def serving(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def over_kiso(app: Hinoki) -> dict[str, Answer]:
    answers: dict[str, Answer] = {}
    async with serving(app) as port:
        for target in PATHS:
            reply = await fetch(port, "GET", target, host="localhost")
            answers[target] = (
                reply.status,
                dict(reply.headers).get("content-type"),
                settled(reply.body),
            )
    return answers


@pytest.fixture
async def gadgets_url(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'wire.sqlite3'}"
    await create_gadgets(url)
    return url


@pytest.mark.parametrize("explicit", [False, True])
async def test_default_settings_send_the_bytes_they_always_sent(
    gadgets_url: str, explicit: bool
) -> None:
    wire = ResponseSettings() if explicit else None
    assert await over_asgi(build_app(wire, gadgets_url)) == DEFAULT_ANSWERS
    assert await over_kiso(build_app(wire, gadgets_url)) == DEFAULT_ANSWERS


def test_default_settings_keep_every_route_on_its_lane(gadgets_url: str) -> None:
    app = build_app(ResponseSettings(), gadgets_url)
    lanes = lanes_of(app)
    chosen = {route.path: lanes[id(route)] for route in app.routes}
    assert chosen["/gadgets"] == ("native", "eligible")
    assert chosen["/stamps"] == ("native", "native_dispatch")


def wired_expectation(target: str) -> Answer:
    """Django has no twin of Hinoki's error bodies: they are what ``json.dumps``
    writes (its separators, escaped text) with the content type ninja sends."""
    if target in NINJA_ANSWERS:
        return NINJA_ANSWERS[target]
    status, content_type, body = DEFAULT_ANSWERS[target]
    if content_type is None:
        return status, None, body
    return status, NINJA_JSON, as_json_dumps(body)


@pytest.mark.parametrize("server", ["asgi", "kiso"])
async def test_response_settings_write_the_bytes_django_and_ninja_write(
    gadgets_url: str, server: str
) -> None:
    app = build_app(DJANGO, gadgets_url)
    answers = await (over_asgi(app) if server == "asgi" else over_kiso(app))
    assert answers.keys() == DEFAULT_ANSWERS.keys()
    for target, answer in answers.items():
        expected = wired_expectation(target)
        assert answer == expected, target


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            {"datetime_utc": "Z"},
            b'[{"name":"caf\xc3\xa9","at":"2026-01-02T03:04:05.678901Z",'
            b'"local":"2026-01-02T05:04:05.678901+02:00",'
            b'"sub_milli":"2026-01-02T03:04:05.000123Z",'
            b'"whole":"2026-01-02T03:04:05Z","maybe":null}]',
        ),
        (
            {"datetime_precision": "ms"},
            b'[{"name":"caf\xc3\xa9","at":"2026-01-02T03:04:05.678+00:00",'
            b'"local":"2026-01-02T05:04:05.678+02:00",'
            b'"sub_milli":"2026-01-02T03:04:05.000+00:00",'
            b'"whole":"2026-01-02T03:04:05+00:00","maybe":null}]',
        ),
        (
            {"json_separators": "spaced"},
            b'[{"name": "caf\xc3\xa9", "at": "2026-01-02T03:04:05.678901+00:00", '
            b'"local": "2026-01-02T05:04:05.678901+02:00", '
            b'"sub_milli": "2026-01-02T03:04:05.000123+00:00", '
            b'"whole": "2026-01-02T03:04:05+00:00", "maybe": null}]',
        ),
        (
            {"ensure_ascii": True},
            DEFAULT_ANSWERS["/stamps"][2].replace(b"\xc3\xa9", b"\\u00e9"),
        ),
    ],
)
async def test_each_wire_option_changes_only_its_own_bytes(
    options: dict[str, object], expected: bytes
) -> None:
    app = build_app(ResponseSettings(**options))  # type: ignore[arg-type]
    async with ASGIClient(app, host="localhost") as client:
        reply = await client.get("/stamps")
    assert reply.raw == expected
    assert reply.headers["content-type"] == JSON


async def test_the_charset_names_the_answer_but_not_the_negotiation() -> None:
    app = build_app(ResponseSettings(json_charset=True), openapi_url="/openapi.json")
    async with ASGIClient(app, host="localhost") as client:
        for accept in ("application/json", "*/*", "application/*"):
            reply = await client.get("/rows", headers={"accept": accept})
            assert reply.headers["content-type"] == NINJA_JSON, accept
        refused = await client.get("/rows", headers={"accept": "text/csv"})
        assert refused.status == 406
        document = await client.get("/openapi.json")
    plain = build_app(openapi_url="/openapi.json")
    async with ASGIClient(plain, host="localhost") as client:
        baseline = await client.get("/openapi.json")
    assert document.status == baseline.status == 200
    assert document.raw == baseline.raw
    assert document.headers["content-type"] == baseline.headers["content-type"] == JSON


def test_response_settings_refuse_unknown_values_without_echoing_them() -> None:
    bad: list[dict[str, object]] = [
        {"datetime_utc": "z"},
        {"datetime_utc": 0},
        {"datetime_precision": "ns"},
        {"json_separators": "tight"},
        {"ensure_ascii": "yes"},
        {"json_charset": 1},
    ]
    for options in bad:
        (name,) = options
        with pytest.raises(ValueError, match=name) as raised:
            ResponseSettings(**options)  # type: ignore[arg-type]
        assert str(options[name]) not in str(raised.value) or options[name] == 0


def test_response_settings_load_from_the_environment() -> None:
    wire = AppSettings.load(
        env={
            "RESPONSE__DATETIME_UTC": "Z",
            "RESPONSE__DATETIME_PRECISION": "ms",
            "RESPONSE__JSON_SEPARATORS": "spaced",
            "RESPONSE__JSON_CHARSET": "true",
        }
    ).response
    assert (wire.datetime_utc, wire.datetime_precision) == ("Z", "ms")
    assert (wire.json_separators, wire.json_charset) == ("spaced", True)
    with pytest.raises(SettingsError, match="RESPONSE__DATETIME_UTC"):
        AppSettings.load(env={"RESPONSE__DATETIME_UTC": "utc"})


def test_default_wire_settings_build_no_renderer_and_options_build_one() -> None:
    assert ResponseSettings().json_renderer() is None
    renderer = ResponseSettings(json_charset=True).json_renderer()
    assert renderer is not None
    assert renderer.media_type == JSON
    assert renderer.content_type == NINJA_JSON
    assert not is_default_json_renderer(renderer)
    assert is_native_renderer(renderer)


def test_the_lane_of_a_generated_list_names_the_response_options(
    gadgets_url: str,
) -> None:
    app = build_app(ResponseSettings(json_separators="spaced"), gadgets_url)
    lanes = lanes_of(app)
    chosen = {route.path: lanes[id(route)] for route in app.routes}
    assert chosen["/gadgets"] == ("python", "response_options")
    assert chosen["/stamps"] == ("native", "native_dispatch")


async def test_a_route_that_names_its_renderers_keeps_them() -> None:
    @http.get("/plain", renderers=[JSONRenderer()])
    async def plain() -> dict[str, object]:
        return {"a": 1, "at": MICRO}

    @http.get("/own", renderers=[JSONRenderer(json_separators="spaced")])
    async def own() -> dict[str, object]:
        return {"a": 1, "b": [1, 2]}

    app = Hinoki(
        settings=AppSettings(allowed_hosts=("localhost",), response=DJANGO),
        include=[plain, own],
    )
    async with ASGIClient(app, host="localhost") as client:
        kept = await client.get("/plain")
        spaced = await client.get("/own")
        missing = await client.get("/nope")
    assert kept.raw == b'{"a":1,"at":"2026-01-02T03:04:05.678901+00:00"}'
    assert kept.headers["content-type"] == JSON
    assert spaced.raw == b'{"a": 1, "b": [1, 2]}'
    assert missing.headers["content-type"] == NINJA_JSON  # error bodies follow settings


async def test_an_error_formatter_keeps_its_say_and_the_default_body_follows_wire() -> (
    None
):
    def formatter(event: ErrorEvent) -> HandlerResponse | None:
        if event.status == 404 and event.code == "gone":
            return HandlerResponse(404, body=b"custom", content_type="text/plain")
        return None

    app = Hinoki(
        settings=AppSettings(allowed_hosts=("localhost",), response=DJANGO),
        include=[gone, typed],
        error_formatter=formatter,
    )
    async with ASGIClient(app, host="localhost") as client:
        custom = await client.get("/gone")
        default = await client.get("/typed", query="n=x")
    assert (custom.status, custom.raw) == (404, b"custom")
    assert default.status == 422
    assert default.headers["content-type"] == NINJA_JSON
    assert b'"error": "validation_error"' in default.raw


def test_core_writes_wire_forms_for_dates_and_times() -> None:
    value = {
        "utc": MICRO,
        "naive": NAIVE,
        "time": time(1, 2, 3, 456789),
        "aware_time": time(1, 2, 3, 456789, tzinfo=UTC),
        "day": date(2026, 1, 2),
        "list": [1, {"k": [MICRO]}],
    }
    wire = core.JsonWire(spaced=True, utc_z=True, millis=True)
    assert core.encode_json(value, wire=wire) == (
        b'{"utc": "2026-01-02T03:04:05.678Z", "naive": "2026-01-02T03:04:05.678", '
        b'"time": "01:02:03.456", "aware_time": "01:02:03.456+00:00", '
        b'"day": "2026-01-02", "list": [1, {"k": ["2026-01-02T03:04:05.678Z"]}]}'
    )
    assert core.encode_json(value, wire=core.JsonWire()) == core.encode_json(value)
    assert core.encode_json(value, None, True, wire=wire).startswith(
        b'{"aware_time": "01:02:03.456+00:00", "day"'
    )
    # indent wins over the spaced item separator, as in json.dumps
    assert (
        core.encode_json([1, 2], 2, wire=wire) == json.dumps([1, 2], indent=2).encode()
    )
    assert core.encode_json({"a": []}, wire=wire) == json.dumps({"a": []}).encode()
    assert (wire.spaced, wire.utc_z, wire.millis) == (True, True, True)


async def test_the_servers_own_refusals_follow_the_wire_settings() -> None:
    settings = AppSettings(
        allowed_hosts=("localhost",),
        execution=ExecutionSettings(max_query_bytes=64, max_header_bytes=2048),
        response=DJANGO,
    )
    app = Hinoki(settings=settings, include=[rows])
    async with serving(app) as port:
        long_query = await fetch(port, "GET", "/rows?" + "q=1&" * 40, host="localhost")
        big_header = await fetch(
            port, "GET", "/rows", f"x: {'a' * 3000}\r\n", host="localhost"
        )
    for reply, status, code in (
        (long_query, 414, "uri_too_long"),
        (big_header, 431, "headers_too_large"),
    ):
        assert reply.status == status
        assert dict(reply.headers)["content-type"] == NINJA_JSON
        assert settled(reply.body) == (
            b'{"error": "%s", "request_id": "<id>"}' % code.encode()
        )


@http.get("/sync")
def sync_handler() -> dict[str, object]:
    return {"at": MICRO}


@http.get("/secure", access=Access(auth=TokenAuth()))
async def secure(caller: Caller[str]) -> dict[str, object]:
    return {"who": caller.id, "at": MICRO}


@http.post("/atomic", atomic=True, status=201)
async def atomic_write() -> dict[str, object]:
    return {"at": MICRO}


class Things(API):
    @http.get("/things")
    async def things(self) -> dict[str, object]:
        return {"at": MICRO}


async def test_every_handler_shape_writes_the_wire_form_on_both_servers(
    gadgets_url: str,
) -> None:
    cases: tuple[tuple[str, str, dict[str, str], int, bytes | None], ...] = (
        ("GET", "/sync", {}, 200, b'{"at": "2026-01-02T03:04:05.678Z"}'),
        (
            "GET",
            "/secure",
            {"authorization": "Bearer editor-token"},
            200,
            b'{"who": "u-editor", "at": "2026-01-02T03:04:05.678Z"}',
        ),
        ("POST", "/atomic", {"origin": "http://localhost"}, 201, None),
        ("GET", "/things", {}, 200, b'{"at": "2026-01-02T03:04:05.678Z"}'),
    )
    include: list[Includable] = [sync_handler, secure, atomic_write, Things]
    settings = AppSettings(allowed_hosts=("localhost",), response=DJANGO)
    modules = [DatabaseModule(gadgets_url)]
    kiso_app = Hinoki(settings=settings, include=include, modules=modules)
    asgi_app = Hinoki(settings=settings, include=include, modules=modules)
    async with serving(kiso_app) as port, ASGIClient(asgi_app, host="localhost") as c:
        for method, path, headers, status, body in cases:
            wanted = body or b'{"at": "2026-01-02T03:04:05.678Z"}'
            over_asgi_reply = await c.request(method, path, headers=headers)
            extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            over_kiso_reply = await fetch(
                port,
                method,
                path,
                extra + ("content-length: 0\r\n" if method == "POST" else ""),
                host="localhost",
            )
            assert over_asgi_reply.status == over_kiso_reply.status == status, path
            assert over_asgi_reply.raw == over_kiso_reply.body == wanted, path
            assert over_asgi_reply.headers["content-type"] == NINJA_JSON, path
            assert dict(over_kiso_reply.headers)["content-type"] == NINJA_JSON, path
