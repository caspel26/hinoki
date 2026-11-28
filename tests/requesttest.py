"""The request object: registration rules and what handlers see."""

from typing import Any

import pytest

from hinoki import API, Hinoki, Schema, core, http
from hinoki.errors import RegistrationError
from hinoki.http import Request
from hinoki.http.request import Headers
from hinoki.request import Headers as LegacyHeaders
from hinoki.request import Request as LegacyRequest
from hinoki.runtime.binding import bind
from tests.harness import Client, Pool


def test_legacy_request_module_reexports_http_types() -> None:
    assert LegacyHeaders is Headers
    assert LegacyRequest is Request


@http.get("/echo/{name}")
async def echo(request: Request, name: str, tag: str = "") -> dict[str, Any]:
    return {
        "method": request.method,
        "path": request.path,
        "host": request.headers["Host"],
        "agent": request.headers.get("USER-AGENT"),
        "tag": tag,
        "tags": request.GET.getlist("tag"),
        "last": request.GET.get("tag"),
        "cookies": request.COOKIES,
        "user": request.user,
        "params": request.path_params,
        "rid": request.request_id,
    }


@http.post("/raw")
def raw(request: Request) -> dict[str, Any]:
    return {
        "length": len(request.body),
        "type": request.content_type,
        "data": request.data,
    }


class Things(API, path="/things"):
    @http.get("/")
    async def listing(self, request: Request) -> dict[str, str]:
        return {"method": request.method}


async def started(pool: Pool) -> Client:
    app = Hinoki()
    app.include(echo, raw, Things)
    return await pool.start(app)


async def test_handlers_read_the_request_like_django(pool: Pool) -> None:
    client = await started(pool)
    reply = await client.request(
        "GET",
        "/echo/ada",
        query="tag=a&tag=b",
        headers={"Host": "example.test", "user-agent": "t", "cookie": "s=1; x=2"},
    )
    assert reply.status == 422  # `tag` is bound as a scalar: duplicates are refused
    reply = await client.request(
        "GET",
        "/echo/ada",
        query="other=a&other=b",
        headers={"Host": "example.test", "user-agent": "t", "cookie": "s=1; x=2"},
    )
    body = reply.body
    assert (body["method"], body["path"], body["host"]) == (
        "GET",
        "/echo/ada",
        "example.test",
    )
    assert body["agent"] == "t"
    assert body["cookies"] == {"s": "1", "x": "2"}
    assert body["params"] == {"name": "ada"}
    assert body["user"] is None
    assert body["rid"] == reply.headers["x-request-id"]


async def test_query_values_are_a_list_or_the_last(pool: Pool) -> None:
    client = await started(pool)
    reply = await client.request(
        "GET", "/echo/ada", query="tag=a", headers={"host": "h"}
    )
    assert (reply.body["tags"], reply.body["last"]) == (["a"], "a")


async def test_the_body_is_available_without_a_schema_and_parsed_once(
    pool: Pool,
) -> None:
    client = await started(pool)
    reply = await client.request(
        "POST", "/raw", b'{"a": 1}', content_type="application/json; charset=utf-8"
    )
    assert reply.body == {"length": 8, "type": "application/json", "data": {"a": 1}}
    wrong = await client.request("POST", "/raw", b"a=1", content_type="text/plain")
    assert wrong.status == 415


async def test_api_classes_receive_the_request_after_self(pool: Pool) -> None:
    client = await started(pool)
    assert (await client.request("GET", "/things")).body == {"method": "GET"}


def test_cookie_parsing_is_forgiving_and_first_value_wins() -> None:
    assert core.parse_cookie_header('a=1; b="two"; a=3; junk; =x') == {
        "a": "1",
        "b": "two",
    }


@http.get("/bare")
def bare() -> dict[str, str]:
    return {"declared": "no"}


@http.get("/bare/{item}")
async def bare_path(item: int) -> dict[str, int]:
    return {"item": item}


class Quiet(API, path="/quiet"):
    @http.get("/")
    def index(self) -> dict[str, str]:
        return {"class": "no request"}

    @http.get("/with")
    def with_request(self, request: Request) -> dict[str, str]:
        return {"method": request.method}


async def test_the_request_is_optional_and_passed_only_when_declared(
    pool: Pool,
) -> None:
    app = Hinoki()
    app.include(bare, bare_path, Quiet)
    client = await pool.start(app)
    assert (await client.request("GET", "/bare")).body == {"declared": "no"}
    assert (await client.request("GET", "/bare/7")).body == {"item": 7}
    assert (await client.request("GET", "/quiet")).body == {"class": "no request"}
    assert (await client.request("GET", "/quiet/with")).body == {"method": "GET"}


def test_a_declared_request_must_be_first_and_annotated() -> None:
    @http.get("/late/{x}")
    def late(x: int, request: Request) -> None: ...

    @http.get("/api")
    def untyped(request) -> None: ...  # type: ignore[no-untyped-def]

    @http.get("/two")
    def two(request: Request, other: Request) -> None: ...

    @http.get("/wrong")
    def wrong(request: int) -> None: ...

    for target, message in (
        (late, "must be the first"),
        (untyped, "annotate the `request`"),
        (two, "must be the first"),
        (wrong, "annotate the `request`"),
    ):
        with pytest.raises(RegistrationError, match=message):
            Hinoki().include(target)


def test_headers_stay_case_insensitive_however_they_are_built() -> None:
    source = {"content-type": "text/plain", "x-trace": "1"}
    lowered = Headers.lowered(source)
    source["x-trace"] = "changed"  # the copy does not follow its source
    assert lowered["X-Trace"] == "1" and lowered.get("Content-Type") == "text/plain"
    assert Headers({"X-Trace": "2"})["x-trace"] == "2"
    by_hand = Request(
        method="GET",
        path="/",
        scheme="http",
        host="example.test",
        client=None,
        headers={"Content-Type": "Application/JSON; charset=utf-8"},
        query={},
        body=b"",
        path_params={},
        user=None,
        request_id="",
    )
    assert by_hand.content_type == "application/json"


class Note(Schema):
    text: str


@http.post("/notes")
async def add_note(data: Note) -> dict[str, str]:
    return {"text": data.text}


def test_a_binding_knows_at_registration_whether_it_reads_a_body() -> None:
    app = Hinoki()
    app.include(echo, raw, add_note)
    takes = {route.path: bind(route).needs_body for route in app.routes}
    assert takes == {"/echo/{name}": False, "/raw": False, "/notes": True}
