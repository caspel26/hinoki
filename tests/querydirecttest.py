"""Optional and constrained query parameters declared on a handler, on ASGI, WSGI
and the Rust server."""

from __future__ import annotations

import json
from typing import Annotated, Any
from uuid import UUID

import pytest
from openapi_spec_validator import validate

from hinoki import Access, Field, Hinoki, Schema, http
from hinoki.__main__ import main
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.errors import RegistrationError
from hinoki.http import Query
from hinoki.rules import Project, RuleSet, Schemas
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from hinoki.wsgi import WSGIAdapter
from tests.kisoservertest import fetch
from tests.mcpapptest import call, reader, rpc, tool
from tests.wsgitest import call as wsgi_call
from tests.xmlnativelanetest import recording

OWNER = "00000000-0000-0000-0000-000000000001"
OWNER_ID = UUID(OWNER)

Short = Annotated[str, Field(max_length=5, min_length=2)]


class Same(Schema):
    """The constrained parameters of ``search``, as ``Query[Schema]`` fields."""

    q: Annotated[str, Field(max_length=5, min_length=2)] | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    code: Annotated[str, Field(pattern="[a-z]+")] | None = None
    ratio: Annotated[float, Field(gt=0)] | None = None


@http.get("/direct/search")
async def search(
    q: Annotated[str, Field(max_length=5, min_length=2)] | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    code: Annotated[str | None, Field(pattern="[a-z]+")] = None,
    ratio: Annotated[Annotated[float, Field(gt=0)] | None, Field()] = None,
) -> dict[str, Any]:
    return {"q": q, "limit": limit, "code": code, "ratio": ratio}


@http.get("/direct/same")
async def same(filters: Query[Same]) -> dict[str, Any]:
    return filters.to_dict()


@http.get("/direct/plain")
async def plain(
    q: str | None = None,
    page: int | None = None,
    flag: bool | None = None,
    owner: UUID | None = None,
) -> dict[str, Any]:
    return {"q": q, "page": page, "flag": flag, "owner": owner and str(owner)}


@http.delete("/direct/plain")
def forget(q: str | None = None) -> dict[str, Any]:
    return {"q": q}


@http.get("/direct/required")
def required(
    name: Annotated[str, Field(strip=True, lower=True, max_length=8)],
    dump: Short = "ab",
) -> dict[str, str]:
    return {"name": name, "dump": dump}


def build() -> Hinoki:
    return Hinoki(include=[search, same, plain, forget, required])


REQUESTS = [
    ("GET", "/direct/search", ""),
    ("GET", "/direct/search", "q=abc&limit=7&code=x&ratio=0.5"),
    ("GET", "/direct/search", "q=toolong&limit=0&code=X1&ratio=-1"),
    ("GET", "/direct/search", "q=a&limit=101"),
    ("GET", "/direct/search", "limit=many"),
    ("GET", "/direct/search", "limit=2&limit=3"),
    ("GET", "/direct/search", "q="),
    ("GET", "/direct/plain", ""),
    ("GET", "/direct/plain", f"q=&page=2&flag=true&owner={OWNER}"),
    ("GET", "/direct/plain", "page=x&owner=nope"),
    ("DELETE", "/direct/plain", ""),
    ("DELETE", "/direct/plain", "q=a"),
    ("GET", "/direct/required", ""),
    ("GET", "/direct/required", "name=%20ADA%20"),
    ("GET", "/direct/required", "name=ada&dump=x"),
    ("GET", "/direct/plain", "q=a%00b"),
]


async def asgi_answers() -> list[tuple[int, Any]]:
    async with ASGIClient(build()) as client:
        replies = [
            await client.request(method, path, query=query)
            for method, path, query in REQUESTS
        ]
    return [(r.status, r.body.get("details", r.body)) for r in replies]


async def test_values_defaults_and_problems() -> None:
    found = await asgi_answers()
    assert found[-1][0] == 422
    assert found[0] == (200, {"q": None, "limit": 20, "code": None, "ratio": None})
    assert found[1] == (200, {"q": "abc", "limit": 7, "code": "x", "ratio": 0.5})
    assert [(d["path"], d["code"]) for d in found[2][1]] == [
        ("q", "max_length"),
        ("limit", "ge"),
        ("code", "pattern"),
        ("ratio", "gt"),
    ]
    assert [(d["path"], d["code"]) for d in found[4][1]] == [("limit", "type")]
    assert [(d["path"], d["code"]) for d in found[5][1]] == [("limit", "duplicate")]
    assert [(d["path"], d["code"]) for d in found[6][1]] == [("q", "min_length")]
    assert found[7] == (200, {"q": None, "page": None, "flag": None, "owner": None})
    assert found[8] == (200, {"q": "", "page": 2, "flag": True, "owner": OWNER})
    assert [(d["path"], d["code"]) for d in found[9][1]] == [
        ("page", "type"),
        ("owner", "type"),
    ]
    assert found[10] == (200, {"q": None})
    assert found[11] == (200, {"q": "a"})
    assert [(d["path"], d["code"]) for d in found[12][1]] == [("name", "required")]
    assert found[13] == (200, {"name": "ada", "dump": "ab"})
    assert [(d["path"], d["code"]) for d in found[14][1]] == [("dump", "min_length")]


async def test_a_constraint_problem_reads_like_the_query_schema_one() -> None:
    query = "q=toolong&limit=0&code=X1&ratio=-1"
    async with ASGIClient(build()) as client:
        direct = await client.get("/direct/search", query=query)
        schema = await client.get("/direct/same", query=query)
    assert direct.status == schema.status == 422
    assert direct.body["details"] == [
        {**item, "path": item["path"].removeprefix("filters.")}
        for item in schema.body["details"]
    ]


async def test_wsgi_answers_like_asgi() -> None:
    expected = await asgi_answers()
    adapter = WSGIAdapter(build())
    try:
        found = [wsgi_call(adapter, m, p, query=q) for m, p, q in REQUESTS]
    finally:
        adapter.close()
    assert [
        (int(status.split()[0]), body.get("details", body)) for status, _, body in found
    ] == expected


@pytest.mark.parametrize("native_dispatch", [False, True])
async def test_the_rust_server_answers_like_asgi(native_dispatch: bool) -> None:
    expected = await asgi_answers()
    worker = KisoWorker(build(), "127.0.0.1", 0, native_dispatch=native_dispatch)
    lanes: list[str] = []
    pipeline = worker.pipeline
    pipeline.handle_native = recording(lanes, "native", pipeline.handle_native)  # type: ignore[method-assign]
    pipeline.handle_unfinished = recording(lanes, "python", pipeline.handle_unfinished)  # type: ignore[method-assign]
    port = await worker.start()
    try:
        found = []
        for method, path, query in REQUESTS:
            target = f"{path}?{query}" if query else path
            got = await fetch(port, method, target)
            body = got.json()
            found.append((got.status, body.get("details", body)))
    finally:
        await worker.stop()
    assert found == expected
    if not native_dispatch:
        # constrained parameters stay on the Python lane; a None default does not
        by_path = [path for _, path, _ in REQUESTS]
        assert lanes == [
            "native" if path == "/direct/plain" else "python" for path in by_path
        ]


def test_the_openapi_document_describes_the_parameters() -> None:
    document = build().openapi()
    validate(document)
    paths = document["paths"]
    found = {p["name"]: p for p in paths["/direct/search"]["get"]["parameters"]}
    schema = {p["name"]: p for p in paths["/direct/same"]["get"]["parameters"]}
    assert found["q"] == {
        "name": "q",
        "in": "query",
        "required": False,
        "schema": {"type": "string", "minLength": 2, "maxLength": 5},
    }
    assert found["limit"]["schema"] == {**schema["limit"]["schema"], "default": 20}
    plain_ones = {p["name"]: p for p in paths["/direct/plain"]["get"]["parameters"]}
    assert plain_ones["q"] == {
        "name": "q",
        "in": "query",
        "required": False,
        "schema": {"type": "string"},
    }
    needed = {p["name"]: p for p in paths["/direct/required"]["get"]["parameters"]}
    assert needed["name"]["required"] is True
    assert not [name for name in document["components"]["schemas"] if "Query" in name]


def test_a_default_that_satisfies_its_field_is_published() -> None:
    @http.get("/defaults")
    async def defaults(
        n: Annotated[int, Field(ge=21)] = 21,
        ratio: Annotated[float, Field(gt=1.5)] = 2,
        owner: Annotated[UUID, Field(description="x")] = OWNER_ID,
    ) -> None: ...

    document = Hinoki(include=[defaults]).openapi()
    validate(document)
    parameters = document["paths"]["/defaults"]["get"]["parameters"]
    assert [p["schema"].get("default") for p in parameters] == [21, 2, None]


async def test_notes_reach_the_openapi_document() -> None:
    @http.get("/noted")
    async def noted(
        q: Annotated[str, Field(description="Free text", deprecated=True)] = "",
    ) -> str:
        return q

    parameter = Hinoki(include=[noted]).openapi()["paths"]["/noted"]["get"][
        "parameters"
    ][0]
    assert parameter["schema"]["description"] == "Free text"
    assert parameter["schema"]["deprecated"] is True


async def test_a_mcp_tool_passes_the_values_to_the_action() -> None:
    @http.get("/tool/search", access=Access(auth=reader.auth))
    async def find(
        q: Short | None = None, limit: Annotated[int, Field(le=9)] = 3
    ) -> dict[str, Any]:
        return {"q": q, "limit": limit}

    app = Hinoki(include=[find])
    app.include(*expose_as_mcp(app, tools=["*.find"], access=reader))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        name = listed[0]["name"]
        properties = listed[0]["inputSchema"]["properties"]
        omitted = await tool(client, name)
        given = await tool(client, name, q="abc", limit=4)
        broken = await tool(client, name, limit=10)
    assert properties["q"] == {"type": "string", "minLength": 2, "maxLength": 5}
    assert omitted["structuredContent"] == {"q": None, "limit": 3}
    assert given["structuredContent"] == {"q": "abc", "limit": 4}
    assert broken["isError"] is True
    assert "limit" in json.dumps(broken)


def test_routes_names_why_a_constrained_route_is_on_the_python_lane(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["routes", "tests.querydirecttest:build", "--format", "json"]) == 0
    reasons = {
        (item["method"], item["path"]): (item["lane"], item["lane_reason"])
        for item in json.loads(capsys.readouterr().out)
    }
    assert reasons[("GET", "/direct/search")] == (
        "python",
        "constrained_query_parameter",
    )
    assert reasons[("GET", "/direct/plain")] == ("native", "native_dispatch")


def test_the_rules_run_over_the_new_parameter_shapes() -> None:
    rules = RuleSet(Schemas.require_string_limits(), Schemas.forbid_exposure("x"))
    assert [
        d.message for d in rules.run(Project(build())) if "failed to run" in d.message
    ] == []


class Refused:
    """Handlers that must not register, with what the error must say."""

    @staticmethod
    def no_default(q: str | None) -> None: ...

    @staticmethod
    def default_field(q: str = Field(description="x")) -> None: ...

    @staticmethod
    def alias(q: Annotated[str, Field(alias="query")] = "") -> None: ...

    @staticmethod
    def wrong_constraint(q: Annotated[int, Field(max_length=3)] = 1) -> None: ...

    @staticmethod
    def listed(q: list[str] | None = None) -> None: ...

    @staticmethod
    def low_default(n: Annotated[int, Field(ge=23)] = 0) -> None: ...

    @staticmethod
    def long_default(q: Annotated[str, Field(max_length=2)] | None = "abc") -> None: ...

    @staticmethod
    def rewritten_default(q: Annotated[str, Field(strip=True)] = " a ") -> None: ...

    @staticmethod
    def text_uuid(q: Annotated[UUID, Field(description="x")] = OWNER) -> None: ...  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("handler", "says"),
    [
        (Refused.no_default, "needs a default; add `= None`"),
        (Refused.default_field, "has `Field(...)` as its default"),
        (Refused.alias, "cannot set alias"),
        (Refused.wrong_constraint, "query parameter 'q'"),
        (Refused.listed, "`q: str | None = None`"),
        (Refused.low_default, "the default 0 of the query parameter 'n' must be"),
        (Refused.long_default, "change the default or the `Field(...)`"),
        (Refused.rewritten_default, "reads its default ' a ' as 'a'"),
        (Refused.text_uuid, "write that as the default"),
    ],
)
def test_a_parameter_that_cannot_be_bound_says_what_to_write(
    handler: Any, says: str
) -> None:
    with pytest.raises(RegistrationError) as found:
        Hinoki(include=[http.get("/refused")(handler)])
    assert says in str(found.value)


@pytest.mark.parametrize(
    ("annotation", "says"),
    [
        (str | None, "is always present; remove `| None`"),
        (Annotated[str, Field(max_length=3)], "on the path parameter 'q'"),
    ],
)
def test_a_path_parameter_is_neither_optional_nor_constrained(
    annotation: object, says: str
) -> None:
    def handler(q: str) -> None: ...

    handler.__annotations__ = {"q": annotation, "return": None}
    with pytest.raises(RegistrationError) as found:
        Hinoki(include=[http.get("/refused/{q}")(handler)])
    assert says in str(found.value)
