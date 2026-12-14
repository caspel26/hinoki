"""``input_errors=errors.InputErrors(...)``: request validation failures answer
the class the nearest scope declares for their source (route, then class or
group, then ``Mount``, then the application), on the asyncio path and on Kiso's
native lane alike; without one the answer stays ``422 validation_error``."""

import json
from typing import Annotated, Any, Literal

import pytest

from hinoki import Hinoki, http
from hinoki.api import API
from hinoki.errors import (
    APIError,
    InputErrors,
    InputProblem,
    ValidationError,
    ValidationType,
)
from hinoki.routing import Mount, RouteGroup
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Field, Schema
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

LANES = ["asgi", "kiso"]


class BadPayload(APIError):
    status = 400
    code = "022_001"
    message = "Invalid payload."


class BadParams(APIError):
    status = 422
    code = "033_001"
    message = "Invalid parameters."


class Rejected(APIError):
    status = 409
    code = "rejected"
    message = "Rejected."


class Item(Schema):
    name: str


SPLIT = InputErrors(body=BadPayload, query=BadParams, path=BadParams)
group = RouteGroup("/a", input_errors=SPLIT)


@group.post("/{n}")
async def write(n: int, item: Item, limit: int = 10) -> dict[str, int]:
    return {"n": n, "limit": limit}


@group.get("/own/{n}", input_errors=InputErrors(default=Rejected))
async def own(n: int) -> dict[str, int]:
    return {"n": n}


@group.get("/raised")
async def raised() -> dict[str, int]:
    raise ValidationError([])


@http.post("/plain/{n}")
async def plain(n: int, item: Item, limit: int = 10) -> dict[str, int]:
    return {"n": n, "limit": limit}


@http.get("/mounted/{n}")
async def mounted(n: int) -> dict[str, int]:
    return {"n": n}


class Things(API, path="/things", input_errors=InputErrors(query=BadParams)):
    @http.get("/")
    async def listing(self, limit: int = 10) -> dict[str, int]:
        return {"limit": limit}


def make_app(app_errors: InputErrors | None = None) -> Hinoki:
    return Hinoki(
        include=[
            group,
            plain,
            Things,
            Mount("/m", mounted, input_errors=InputErrors(path=Rejected)),
        ],
        input_errors=app_errors,
    )


async def call(
    app: Hinoki, lane: str, method: str, target: str, payload: object = None
) -> tuple[int, Any, dict[str, str]]:
    """Status, JSON body and headers of one request on ``lane``."""
    if lane == "asgi":
        path, _, query = target.partition("?")
        async with ASGIClient(app) as client:
            reply = await client.request(method, path, query=query, json=payload)
        return reply.status, reply.body, reply.headers
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    try:
        raw = b"" if payload is None else json.dumps(payload).encode()
        extra = (
            f"content-type: application/json\r\ncontent-length: {len(raw)}\r\n"
            if raw
            else ""
        )
        received = await fetch(port, method, target, extra=extra, body=raw)
    finally:
        await worker.stop()
    body = received.json() if received.body else None
    return received.status, body, dict(received.headers)


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("target", "payload", "status", "code"),
    [
        ("/a/1", {"name": 3}, 400, "022_001"),
        ("/a/1?limit=x", {"name": "ok"}, 422, "033_001"),
        ("/a/x", {"name": "ok"}, 422, "033_001"),
        ("/a/x", {"name": 3}, 422, "033_001"),  # path comes before body
    ],
)
async def test_each_source_answers_its_class(
    lane: str, target: str, payload: object, status: int, code: str
) -> None:
    got, body, _ = await call(make_app(), lane, "POST", target, payload)
    assert (got, body["error"]) == (status, code)
    assert body["details"]
    assert {"path", "code", "message"} <= set(body["details"][0])


@pytest.mark.parametrize("lane", LANES)
async def test_the_details_list_every_problem(lane: str) -> None:
    _, body, _ = await call(make_app(), lane, "POST", "/a/x?limit=y", {"name": 3})
    assert body["error"] == "033_001"
    assert {d["path"] for d in body["details"]} == {"n", "limit", "item.name"}


@pytest.mark.parametrize("lane", LANES)
async def test_the_nearest_scope_wins(lane: str) -> None:
    app = make_app(InputErrors(default=BadPayload))
    assert (await call(app, lane, "GET", "/a/own/x"))[1]["error"] == "rejected"
    assert (await call(app, lane, "GET", "/m/mounted/x"))[1]["error"] == "rejected"
    assert (await call(app, lane, "GET", "/things?limit=x"))[1]["error"] == "033_001"
    status, body, _ = await call(app, lane, "POST", "/plain/x", {"name": "ok"})
    assert (status, body["error"]) == (400, "022_001")


@pytest.mark.parametrize("lane", LANES)
async def test_without_a_scope_the_default_answer_is_unchanged(lane: str) -> None:
    reference = Hinoki(include=[plain])
    target, payload = "/plain/x?limit=y", {"name": 3}
    expected = await call(reference, lane, "POST", target, payload)
    got = await call(make_app(), lane, "POST", target, payload)
    assert expected[0] == got[0] == 422
    assert {**got[1], "request_id": ""} == {**expected[1], "request_id": ""}
    assert got[1]["error"] == "validation_error"


async def test_a_validation_error_the_action_raises_is_not_remapped() -> None:
    status, body, _ = await call(make_app(), "asgi", "GET", "/a/raised")
    assert (status, body["error"]) == (422, "validation_error")


def test_openapi_documents_the_mapped_classes() -> None:
    paths = make_app().openapi()["paths"]
    answers = paths["/a/{n}"]["post"]["responses"]
    schema = answers["400"]["content"]["application/json"]["schema"]
    assert schema["allOf"][1]["properties"]["error"]["enum"] == ["022_001"]
    assert "033_001" in json.dumps(answers["422"])
    assert "ValidationError" not in json.dumps(answers)
    plain_answers = paths["/plain/{n}"]["post"]["responses"]
    assert "ValidationError" in json.dumps(plain_answers["422"])
    things = paths["/things"]["get"]["responses"]
    assert "033_001" in json.dumps(things["422"])


@pytest.mark.parametrize(
    "cls", [int, Exception, type("Server", (APIError,), {"status": 500})]
)
def test_input_errors_refuses_what_cannot_answer(cls: object) -> None:
    with pytest.raises(TypeError):
        InputErrors(body=cls)  # type: ignore[arg-type]


class Payload(Schema):
    count: int
    name: Annotated[str, Field(min_length=1, max_length=5)]
    kind: Literal["a", "b"] = "a"


SHAPE = {ValidationType.REQUIRED, ValidationType.TYPE, ValidationType.UUID}
seen: list[tuple[InputProblem, ...]] = []


def entry(problem: InputProblem) -> dict[str, object]:
    return {"loc": list(problem.loc), "type": str(problem.type), "msg": problem.msg}


def split(problems: tuple[InputProblem, ...]) -> APIError:
    """Shape problems, and any problem outside the body, answer 422; otherwise
    the body's value problems answer 400."""
    seen.append(problems)
    shape = [p for p in problems if p.type in SHAPE or p.source != "body"]
    if shape:
        return BadParams(details=[entry(p) for p in shape])
    return BadPayload(details=[entry(p) for p in problems])


answered = RouteGroup(
    "/split", input_errors=InputErrors(answer=split, declares=(BadPayload, BadParams))
)


@answered.post("/{n}")
async def split_write(
    n: int, payload: Payload, limit: Annotated[int, Field(ge=1)] = 10
) -> dict[str, int]:
    return {"n": n, "limit": limit}


def keep_default(problems: tuple[InputProblem, ...]) -> APIError | None:
    return None


@http.get("/fallback/{n}", input_errors=keep_default)
async def fallback(n: int) -> dict[str, int]:
    return {"n": n}


@http.get(
    "/fallback-class/{n}",
    input_errors=InputErrors(answer=keep_default, default=Rejected),
)
async def fallback_class(n: int) -> dict[str, int]:
    return {"n": n}


@http.get("/wrong/{n}", input_errors=lambda _: "nope")  # type: ignore[arg-type,return-value]
async def wrong(n: int) -> dict[str, int]:
    return {"n": n}


def answered_app() -> Hinoki:
    return Hinoki(include=[answered, fallback, fallback_class, wrong])


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize(
    ("target", "payload", "status", "code", "locs"),
    [
        (
            "/split/1",
            {"count": "x", "name": ""},
            422,
            "033_001",
            [["body", "payload", "count"]],
        ),
        ("/split/1", {"name": "ok"}, 422, "033_001", [["body", "payload", "count"]]),
        (
            "/split/1?limit=0",
            {"count": 1, "name": ""},
            422,
            "033_001",
            [["query", "limit"]],
        ),
        (
            "/split/1",
            {"count": 1, "name": "", "kind": "c"},
            400,
            "022_001",
            [["body", "payload", "name"], ["body", "payload", "kind"]],
        ),
        (
            "/split/1",
            {"count": 1, "name": "toolong"},
            400,
            "022_001",
            [["body", "payload", "name"]],
        ),
    ],
)
async def test_an_answer_callable_splits_one_body(
    lane: str,
    target: str,
    payload: object,
    status: int,
    code: str,
    locs: list[list[str]],
) -> None:
    got, body, _ = await call(answered_app(), lane, "POST", target, payload)
    assert (got, body["error"]) == (status, code)
    assert sorted(d["loc"] for d in body["details"]) == sorted(locs)


async def test_the_answer_sees_every_problem_with_stable_types() -> None:
    seen.clear()
    payload = {"count": 1, "name": "toolong", "kind": "c"}
    await call(answered_app(), "asgi", "POST", "/split/x?limit=0", payload)
    by_loc = {p.loc: p for p in seen[-1]}
    path, limit = by_loc[("path", "n")], by_loc[("query", "limit")]
    name = by_loc[("body", "payload", "name")]
    assert (path.source, path.field, path.type) == ("path", "n", ValidationType.TYPE)
    assert (limit.source, limit.type, limit.ctx) == (
        "query",
        ValidationType.GE,
        {"ge": 1},
    )
    assert (name.source, name.field, name.path) == ("body", "name", "payload.name")
    assert (name.type, name.ctx) == (ValidationType.MAX_LENGTH, {"max_length": 5})
    assert type(name.type) is ValidationType and name.msg
    kind = by_loc[("body", "payload", "kind")]
    assert kind.type is ValidationType.ONE_OF


@pytest.mark.parametrize("lane", LANES)
async def test_an_answer_of_none_falls_back(lane: str) -> None:
    app = answered_app()
    status, body, _ = await call(app, lane, "GET", "/fallback/x")
    assert (status, body["error"]) == (422, "validation_error")
    status, body, _ = await call(app, lane, "GET", "/fallback-class/x")
    assert (status, body["error"]) == (409, "rejected")


async def test_an_answer_that_is_not_an_api_error_is_a_server_fault() -> None:
    status, body, _ = await call(answered_app(), "asgi", "GET", "/wrong/x")
    assert (status, body["error"]) == (500, "internal_error")


def test_openapi_documents_the_declared_classes() -> None:
    paths = answered_app().openapi()["paths"]
    answers = paths["/split/{n}"]["post"]["responses"]
    assert "022_001" in json.dumps(answers["400"])
    assert "033_001" in json.dumps(answers["422"])
    # the answer may return None: the default 422 stays documented
    assert "ValidationError" in json.dumps(answers["422"])
    fallback_answers = paths["/fallback-class/{n}"]["get"]["responses"]
    assert "rejected" in json.dumps(fallback_answers["409"])
    assert "422" not in fallback_answers


async def _async_answer(problems: tuple[InputProblem, ...]) -> APIError:
    return BadParams()


@pytest.mark.parametrize(
    "options",
    [
        {"answer": _async_answer},
        {"answer": "split"},
        {"answer": split, "declares": (int,)},
    ],
)
def test_input_errors_refuses_an_answer_it_cannot_run(options: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        InputErrors(**options)
