"""``security_headers=False`` and ``request_id=False``: one GET action answers
without ``X-Frame-Options``, ``Referrer-Policy`` and the request-id header
(``X-Content-Type-Options`` and HSTS stay) on Kiso, ASGI and WSGI, and nothing
outside that action changes."""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import API, Access, Hinoki, RouteGroup, core, http
from hinoki.__main__ import main
from hinoki.cli.routes import lanes_of
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.errors import APIError
from hinoki.http import File, Request, Response, Stream
from hinoki.ratelimit import MemoryLimits, RateLimit
from hinoki.runtime import RuntimeConfig
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings, SecuritySettings, ServerSettings
from tests.harness import Client
from tests.hostexempttest import (
    SERVERS,
    STARTERS,
    Answer,
    Send,
    exchange,
    kiso_server,
)

KEY = b"k" * 32
HOST = "t"
FRAME = "x-frame-options"
REFERRER = "referrer-policy"
NOSNIFF = "x-content-type-options"
HSTS = "strict-transport-security"
ID = "x-request-id"
_WORK = tempfile.TemporaryDirectory(prefix="hinoki-answerpolicy-")
FILE = Path(_WORK.name) / "probe.txt"
FILE.write_text("probe")


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", KEY),)


class Refused(APIError):
    status = 409
    code = "refused"
    message = "Refused."


@http.get("/health", security_headers=False, request_id=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/quiet", request_id=False)
async def quiet() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/plain", security_headers=False)
async def plain() -> dict[str, str]:
    return {"status": "ok"}


# The same handler output as /health, so any cached header shape could be shared.
@http.get("/other")
async def other() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/refuse", security_headers=False, request_id=False, errors=(Refused,))
async def refuse() -> dict[str, str]:
    raise Refused


@http.get("/crash", security_headers=False, request_id=False)
async def crash() -> dict[str, str]:
    raise RuntimeError("boom")


@http.get("/own", security_headers=False)
async def own() -> Response:
    return Response(
        200, b"{}", [(FRAME, "ALLOW"), (NOSNIFF, "sniff"), (HSTS, "max-age=0")]
    )


# ``Request`` keeps this one on the Python lane of Kiso.
@http.get("/python", security_headers=False, request_id=False)
async def python_lane(request: Request) -> dict[str, str]:
    return {"path": request.path}


@http.get("/ordinary")
async def ordinary_python(request: Request) -> dict[str, str]:
    return {"path": request.path}


@http.get("/typed", security_headers=False, request_id=False)
async def typed(page: int = 1) -> dict[str, int]:
    return {"page": page}


# check_host=False beside both opt-outs, as the documentation example declares it.
@http.get("/probe", check_host=False, security_headers=False, request_id=False)
async def probe() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/token", access=Access(Tokens()), request_id=False)
async def token() -> dict[str, str]:
    return {"status": "ok"}


@http.get("/stream", security_headers=False, request_id=False)
async def stream() -> Stream:
    async def source() -> AsyncIterator[bytes]:
        yield b"one"

    return Stream(source(), content_type="text/plain")


@http.get("/file", security_headers=False, request_id=False)
async def file() -> File:
    return File(str(FILE), filename="probe.txt")


@http.post("/health")
async def write_health() -> dict[str, str]:
    return {}


class Gate:
    """Holds in-flight slots so the next request is answered 503."""

    release: asyncio.Event | None = None
    entered = 0


@http.get("/hold")
async def hold() -> dict[str, str]:
    Gate.entered += 1
    assert Gate.release is not None
    await Gate.release.wait()
    return {"held": "yes"}


def answer_app(**settings: Any) -> Hinoki:
    return Hinoki(
        settings=AppSettings(**settings),
        include=[
            health,
            quiet,
            plain,
            other,
            refuse,
            crash,
            own,
            python_lane,
            ordinary_python,
            typed,
            probe,
            token,
            write_health,
            hold,
        ],
        runtime=RuntimeConfig(sync_workers=1, sync_queue=0),
    )


@http.get("/slow", security_headers=False, request_id=False)
async def slow() -> dict[str, str]:
    await asyncio.sleep(5)
    return {}


def limits_app() -> Hinoki:
    # A short deadline and a small body bound, to reach the 504 and the 413.
    return Hinoki(
        include=[slow, health, other, python_lane, ordinary_python],
        runtime=RuntimeConfig(request_timeout=0.3, max_body_bytes=16),
    )


def streaming_app() -> Hinoki:
    # WSGI cannot serve streamed answers, so these routes have an app of their own.
    return Hinoki(include=[stream, file, other])


async def call(
    send: Send,
    path: str,
    method: str = "GET",
    headers: list[tuple[str, str]] | None = None,
) -> Answer:
    return await send(method, path, HOST, headers)


@pytest.fixture(params=SERVERS)
async def server(request: pytest.FixtureRequest) -> AsyncIterator[tuple[str, Send]]:
    async with STARTERS[request.param](answer_app()) as send:
        yield request.param, send


def has_none(reply: Answer, *names: str) -> bool:
    return not any(name in reply.headers for name in names)


def has_all(reply: Answer, *names: str) -> bool:
    return all(name in reply.headers for name in names)


async def test_an_opted_out_get_and_head_carry_neither_header_set(
    server: tuple[str, Send],
) -> None:
    _, send = server
    reply = await call(send, "/health")
    assert (reply.status, json.loads(reply.body)) == (200, {"status": "ok"})
    assert has_none(reply, FRAME, REFERRER, ID)
    # Only the sniffing guard stays of the policy.
    assert reply.headers[NOSNIFF] == "nosniff"
    head = await call(send, "/health", "HEAD")
    assert (head.status, head.body) == (200, b"")
    assert has_none(head, FRAME, REFERRER, ID)
    assert head.headers[NOSNIFF] == "nosniff"


async def test_each_option_drops_only_its_own_headers(
    server: tuple[str, Send],
) -> None:
    _, send = server
    quiet_reply = await call(send, "/quiet")
    assert has_all(quiet_reply, FRAME, REFERRER, NOSNIFF)
    assert ID not in quiet_reply.headers
    plain_reply = await call(send, "/plain")
    assert plain_reply.headers[ID]
    assert has_none(plain_reply, FRAME, REFERRER)
    assert NOSNIFF in plain_reply.headers


async def test_a_shape_kept_for_one_route_never_answers_another(
    server: tuple[str, Send],
) -> None:
    # /health and /other return the same handler headers, so a cache keyed
    # without the policy would hand one the other's answer.
    _, send = server
    for _ in range(10):
        bare = await call(send, "/health")
        full = await call(send, "/other")
        assert has_none(bare, FRAME, REFERRER, ID)
        assert has_all(full, FRAME, REFERRER, NOSNIFF, ID)
    for _ in range(3):
        assert ID in (await call(send, "/other")).headers
        assert ID not in (await call(send, "/health")).headers


async def test_a_handler_cannot_hand_the_policy_names_back(
    server: tuple[str, Send],
) -> None:
    _, send = server
    reply = await call(send, "/own")
    assert has_none(reply, FRAME, HSTS)
    assert reply.headers[NOSNIFF] == "nosniff"
    assert reply.headers[ID]


@pytest.mark.parametrize("kind", SERVERS)
async def test_hsts_stays_on_an_opted_out_route(kind: str) -> None:
    settings: dict[str, Any] = {
        "security": SecuritySettings(hsts_seconds=3600),
        "server": ServerSettings(
            trusted_proxies=("127.0.0.1/32",), forwarded_headers="forwarded"
        ),
    }
    async with STARTERS[kind](answer_app(**settings)) as send:
        proto = [("forwarded", "proto=https")]
        secure = await call(send, "/plain", headers=proto)
        assert secure.headers[HSTS] == "max-age=3600"
        assert has_none(secure, FRAME, REFERRER)
        assert has_none(await call(send, "/plain"), HSTS)


async def test_errors_after_routing_follow_the_opt_out(
    server: tuple[str, Send],
) -> None:
    _, send = server
    not_acceptable = await call(send, "/health", headers=[("accept", "text/csv")])
    assert not_acceptable.status == 406
    refused = await call(send, "/refuse")
    assert (refused.status, refused.error) == (409, "refused")
    crashed = await call(send, "/crash")
    assert (crashed.status, crashed.error) == (500, "internal_error")
    for reply in (not_acceptable, refused, crashed):
        assert has_none(reply, FRAME, REFERRER, ID)
        assert reply.headers[NOSNIFF] == "nosniff"
    invalid = await call(send, "/typed?page=x")
    assert (invalid.status, invalid.error) == (422, "validation_error")
    assert has_none(invalid, FRAME, REFERRER, ID)
    # The default error body keeps the id the header lost.
    quiet_error = json.loads((await call(send, "/crash")).body)
    assert quiet_error["request_id"]


@pytest.mark.parametrize("kind", SERVERS)
async def test_a_refused_rate_limit_follows_the_opt_out(kind: str) -> None:
    # A policy of its own: the counter lives in the policy's storage.
    @http.get(
        "/limited",
        security_headers=False,
        request_id=False,
        rate_limit=RateLimit(1, 3600, storage=MemoryLimits()),
    )
    async def limited() -> dict[str, str]:
        return {"status": "ok"}

    async with STARTERS[kind](Hinoki(include=[limited])) as send:
        assert (await call(send, "/limited")).status == 200
        refused = await call(send, "/limited")
    assert (refused.status, refused.error) == (429, "rate_limited")
    assert has_none(refused, FRAME, REFERRER, ID)
    assert refused.headers[NOSNIFF] == "nosniff"


async def test_an_error_on_an_action_that_keeps_its_id_header_still_has_it(
    server: tuple[str, Send],
) -> None:
    _, send = server
    reply = await call(send, "/plain", headers=[("accept", "text/csv")])
    assert reply.status == 406
    assert reply.headers[ID]
    assert has_none(reply, FRAME, REFERRER)


async def test_answers_before_a_route_is_chosen_keep_every_header(
    server: tuple[str, Send],
) -> None:
    _, send = server
    for reply in (
        await call(send, "/health", "PATCH"),
        await call(send, "/nope"),
        await call(send, "/health", "DELETE"),
    ):
        assert reply.status in {404, 405}
        assert has_all(reply, FRAME, REFERRER, NOSNIFF, ID)


async def test_a_405_lists_the_registered_methods_and_keeps_the_headers(
    server: tuple[str, Send],
) -> None:
    _, send = server
    reply = await call(send, "/health", "PUT")
    assert (reply.status, reply.headers["allow"]) == (405, "GET, HEAD, POST")
    assert has_all(reply, FRAME, REFERRER, NOSNIFF, ID)


async def test_a_python_lane_action_follows_the_opt_out(
    server: tuple[str, Send],
) -> None:
    _, send = server
    for method in ("GET", "HEAD"):
        reply = await call(send, "/python", method)
        assert reply.status == 200
        assert has_none(reply, FRAME, REFERRER, ID)


async def test_an_unauthenticated_request_follows_the_opt_out(
    server: tuple[str, Send],
) -> None:
    _, send = server
    refused = await call(send, "/token")
    assert refused.status == 401
    assert ID not in refused.headers
    assert has_all(refused, FRAME, REFERRER, NOSNIFF)
    signed = core.jwt_encode(
        core.encode_json({"sub": "probe", "exp": 4_102_444_800}),
        (None, "HS256", KEY, False),
    )
    ok = await call(send, "/token", headers=[("authorization", f"Bearer {signed}")])
    assert (ok.status, ID in ok.headers) == (200, False)


@pytest.mark.parametrize("kind", ["asgi", "kiso"])
async def test_an_opted_out_probe_may_also_skip_the_host_check(kind: str) -> None:
    app = answer_app(allowed_hosts=("app.example.com",))
    async with STARTERS[kind](app) as send:
        reply = await send("GET", "/probe", "10.1.2.3:8000", None)
        assert reply.status == 200
        assert has_none(reply, FRAME, REFERRER, ID)
        refused = await send("GET", "/other", "10.1.2.3:8000", None)
        assert (refused.status, refused.error) == (400, "disallowed_host")
        assert has_all(refused, FRAME, REFERRER, NOSNIFF, ID)


def test_the_probe_routes_are_on_the_lanes_the_tests_mean() -> None:
    app = answer_app()
    lanes = {r.path: lanes_of(app)[id(r)][0] for r in app.routes if r.method == "GET"}
    assert lanes["/health"] == "native"
    assert lanes["/token"] == "native"
    assert lanes["/python"] == "python"
    assert lanes["/ordinary"] == "python"


async def test_a_stream_and_a_file_follow_the_opt_out() -> None:
    # Streams and files are sent by Kiso's own writer, which builds the head.
    async with kiso_server(streaming_app()) as send:
        for path in ("/stream", "/file"):
            reply = await call(send, path)
            assert reply.status == 200
            assert has_none(reply, FRAME, REFERRER, ID)
            assert reply.headers[NOSNIFF] == "nosniff"
        head = await call(send, "/file", "HEAD")
        assert has_none(head, FRAME, REFERRER, ID)


async def test_kiso_answers_a_busy_worker_by_the_chosen_action() -> None:
    Gate.release, Gate.entered = asyncio.Event(), 0
    worker = KisoWorker(answer_app(), "127.0.0.1", 0)  # in-flight bound 4
    port = await worker.start()
    held = []
    try:
        for _ in range(4):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /hold HTTP/1.1\r\nhost: t\r\n\r\n")
            held.append((reader, writer))
        while Gate.entered < 4:
            await asyncio.sleep(0.01)
        busy = await exchange(port, "GET /health HTTP/1.1\r\nhost: t\r\n\r\n")
        other_busy = await exchange(port, "GET /other HTTP/1.1\r\nhost: t\r\n\r\n")
        unrouted = await exchange(port, "GET /nope HTTP/1.1\r\nhost: t\r\n\r\n")
    finally:
        Gate.release.set()
        for _, writer in held:
            writer.close()
        await worker.stop()
    assert (busy.status, busy.error) == (503, "overloaded")
    assert has_none(busy, FRAME, REFERRER, ID)
    assert (other_busy.status, other_busy.error) == (503, "overloaded")
    assert has_all(other_busy, FRAME, REFERRER, NOSNIFF, ID)
    # An unmatched path is answered natively, before any slot is taken.
    assert unrouted.status == 404
    assert has_all(unrouted, FRAME, REFERRER, NOSNIFF, ID)


async def test_kiso_failure_answer_follows_the_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = KisoWorker(answer_app(), "127.0.0.1", 0)

    async def broken(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("the pipeline failed")

    monkeypatch.setattr(worker, "_pipeline_response", broken)
    port = await worker.start()
    try:
        opted_out = await exchange(port, "GET /python HTTP/1.1\r\nhost: t\r\n\r\n")
        ordinary = await exchange(port, "GET /ordinary HTTP/1.1\r\nhost: t\r\n\r\n")
    finally:
        await worker.stop()
    for reply in (opted_out, ordinary):
        assert (reply.status, reply.error) == (500, "internal_error")
    assert has_none(opted_out, FRAME, REFERRER, ID)
    assert opted_out.headers[NOSNIFF] == "nosniff"
    assert has_all(ordinary, FRAME, REFERRER, NOSNIFF, ID)


def test_an_option_set_on_a_non_get_is_refused_when_declared() -> None:
    group = RouteGroup("/x")
    with pytest.raises(ValueError, match="security_headers=False is only for GET"):
        group.post("/a", security_headers=False)
    with pytest.raises(ValueError, match="request_id=False is only for GET"):
        group.delete("/a", request_id=False)
    with pytest.raises(TypeError):
        http.post("/a", request_id=False)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        http.put("/a", security_headers=False)  # type: ignore[call-arg]
    for option in ("security_headers", "request_id"):
        with pytest.raises(ValueError, match="takes True or False"):
            group.get("/a", **{option: "no"})  # type: ignore[arg-type]


def test_a_route_group_and_an_api_method_carry_both_options() -> None:
    group = RouteGroup("/g")

    @group.get("/a", security_headers=False, request_id=False)
    async def grouped() -> dict[str, str]:
        return {}

    class Probes(API):
        prefix = "/p"

        @http.get("/b", request_id=False)
        async def api_method(self) -> dict[str, str]:
            return {}

    route = grouped.__hinoki_route__  # type: ignore[attr-defined]
    assert (route.security_headers, route.request_id) == (False, False)
    api_route = Probes.api_method.__hinoki_route__  # type: ignore[attr-defined]
    assert (api_route.security_headers, api_route.request_id) == (True, False)
    default = health.__hinoki_route__  # type: ignore[attr-defined]
    assert (default.security_headers, default.request_id) == (False, False)
    ordinary = other.__hinoki_route__  # type: ignore[attr-defined]
    assert (ordinary.security_headers, ordinary.request_id) == (True, True)


APP = "tests.answerpolicytest:answer_app"


def test_routes_reports_the_opt_outs(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["routes", APP, "--format", "json"]) == 0
    rows = {(r["method"], r["path"]): r for r in json.loads(capsys.readouterr().out)}
    assert rows["GET", "/health"]["security_headers"] is False
    assert rows["GET", "/health"]["request_id"] is False
    assert rows["GET", "/quiet"]["security_headers"] is True
    assert rows["GET", "/quiet"]["request_id"] is False
    assert rows["GET", "/other"]["request_id"] is True
    assert main(["routes", APP, "--path", "/quiet"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("quiet  no request id")
    assert main(["routes", APP, "--path", "/plain"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("plain  no security headers")
    assert main(["routes", APP, "--path", "/other"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("tests.answerpolicytest.other")


def test_check_lists_the_opt_outs(capsys: pytest.CaptureFixture[str]) -> None:
    main(["check", APP, "--format", "json"])
    listed = {
        (item["method"], item["path"]): item
        for item in json.loads(capsys.readouterr().out)["header_optouts"]
    }
    assert listed["GET", "/health"]["security_headers"] is False
    assert listed["GET", "/quiet"] == {
        "method": "GET",
        "path": "/quiet",
        "handler": "tests.answerpolicytest.quiet",
        "security_headers": True,
        "request_id": False,
    }
    assert ("GET", "/other") not in listed
    main(["check", APP])
    out = capsys.readouterr().out
    assert "Header opt-outs:\n  GET /health (tests.answerpolicytest.health): " in out
    assert "quiet): no request id\n" in out


def test_check_says_nothing_without_an_opt_out(
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = "tests.projects.publicapp:create_app"
    main(["check", app, "--format", "json"])
    assert "header_optouts" not in json.loads(capsys.readouterr().out)
    main(["check", app])
    assert "Header opt-outs" not in capsys.readouterr().out


@pytest.mark.parametrize("kind", SERVERS)
async def test_a_deadline_on_an_opted_out_action_follows_the_opt_out(
    kind: str,
) -> None:
    async with STARTERS[kind](limits_app()) as send:
        reply = await call(send, "/slow")
        assert (reply.status, reply.error) == (504, "timeout")
        assert has_none(reply, FRAME, REFERRER, ID)
        assert reply.headers[NOSNIFF] == "nosniff"


async def test_kiso_answers_a_head_on_the_python_lane_by_the_opt_out() -> None:
    async with kiso_server(answer_app()) as send:
        head = await call(send, "/python", "HEAD")
        assert (head.status, head.body) == (200, b"")
        assert has_none(head, FRAME, REFERRER, ID)
        assert head.headers[NOSNIFF] == "nosniff"
        ordinary = await call(send, "/ordinary", "HEAD")
        assert has_all(ordinary, FRAME, REFERRER, NOSNIFF, ID)


async def test_a_get_with_an_oversized_body_is_answered_by_the_opt_out() -> None:
    # No GET handler reads the body, so no 413 is raised for it: the opted-out
    # action answers 200 without the headers it dropped.
    body = "x" * 64
    request = f"GET /health HTTP/1.1\r\nhost: t\r\ncontent-length: 64\r\n\r\n{body}"
    worker = KisoWorker(limits_app(), "127.0.0.1", 0)
    port = await worker.start()
    try:
        reply = await exchange(port, request)
    finally:
        await worker.stop()
    assert reply.status == 200
    assert has_none(reply, FRAME, REFERRER, ID)
    client = Client(limits_app().asgi())
    assert await client.lifespan_event("startup") == "lifespan.startup.complete"

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body.encode(), "more_body": False}

    sent: list[dict[str, Any]] = []

    async def collect(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/health",
        "raw_path": b"/health",
        "query_string": b"",
        "headers": [(b"host", b"t"), (b"content-length", b"64")],
        "client": ("127.0.0.1", 5000),
    }
    await client.adapter(scope, receive, collect)
    names = {k.decode() for k, _ in sent[0]["headers"]}
    assert sent[0]["status"] == 200
    assert not names & {FRAME, REFERRER, ID}
    await client.lifespan_event("shutdown")
