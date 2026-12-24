"""The application MCP: selected actions served as tools with the caller's identity."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest

from hinoki import Access, Caller, Hinoki, Schema, crud, http
from hinoki.ai.mcpapp import ExposureError, expose_as_mcp, place, select
from hinoki.errors import Conflict
from hinoki.http import Request, Response
from hinoki.orm import Model, field
from hinoki.rules import qualified
from hinoki.settings import AppSettings, ResponseSettings
from hinoki.testing import ASGIClient
from tests.providers import TokenAuth

auth = TokenAuth()
reader = Access(auth=auth)
writer = Access(auth=auth, permissions=["posts:write"])
ITEM = UUID("00000000-0000-0000-0000-000000000001")
HEADERS = {"authorization": "Bearer editor-token"}
JSON = {"content-type": "application/json"}


class NoteIn(Schema):
    title: str


class NoteOut(Schema):
    title: str
    owner: str


class Memo(Model, table="mcp_app_memos"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)


class MemoOut(Schema):
    id: UUID
    title: str


class MemoIn(Schema):
    title: str


@http.get("/notes/{note_id}", access=reader)
async def read_note(request: Request, note_id: str, caller: Caller[str]) -> NoteOut:
    """Read one note."""
    return NoteOut(title=note_id, owner=caller.id)


@http.get("/search", access=reader)
async def search(request: Request, q: str, limit: int = 5) -> dict[str, Any]:
    return {"q": q, "limit": limit}


@http.post("/notes", status=201, access=writer)
async def add_note(request: Request, data: NoteIn, caller: Caller[str]) -> NoteOut:
    return NoteOut(title=data.title, owner=caller.id)


@http.delete("/notes/{note_id}", status=204, access=writer)
async def drop_note(request: Request, note_id: str) -> None: ...


@http.get("/plain")
async def plain_output(request: Request) -> Response:
    return Response(body=b"plain", content_type="text/plain")


@http.get("/secret")
async def public_secret(request: Request) -> dict[str, str]:
    return {"hidden": "yes"}


def build(**options: Any) -> Hinoki:
    app = Hinoki()
    app.include(read_note, search, add_note, drop_note, public_secret)
    tools = options.pop(
        "tools", ["*.read_note", "*.search", "*.add_note", "*.drop_note"]
    )
    app.include(*expose_as_mcp(app, tools=tools, access=reader, **options))
    return app


def rpc(
    method: str, params: dict[str, Any] | None = None, ident: int = 1
) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}


async def call(
    client: ASGIClient,
    message: dict[str, Any],
    headers: dict[str, str] | None = HEADERS,
) -> Any:
    return await client.post("/mcp", json=message, headers=headers)


async def tool(client: ASGIClient, name: str, **arguments: Any) -> dict[str, Any]:
    reply = await call(
        client, rpc("tools/call", {"name": name, "arguments": arguments})
    )
    assert reply.status == 200, reply.body
    return reply.body["result"]  # type: ignore[no-any-return]


async def test_mcp_keeps_the_endpoint_cors_policy_for_tool_responses() -> None:
    origin = "http://app.example"

    @http.get("/catalog", cors=http.Cors(origins=("*",)))
    async def catalog() -> dict[str, int]:
        return {"items": 1}

    app = Hinoki(include=[catalog])
    app.include(
        *expose_as_mcp(
            app, tools=["*.catalog"], access=reader, allowed_origins=[origin]
        )
    )
    async with ASGIClient(app) as client:
        listed = await call(client, rpc("tools/list"))
        name = listed.body["result"]["tools"][0]["name"]
        response = await call(
            client, rpc("tools/call", {"name": name}), {**HEADERS, "origin": origin}
        )
        assert response.status == 200 and not response.body["result"]["isError"]
        assert "access-control-allow-origin" not in response.headers


async def test_initialize_and_listing_show_only_the_allowlisted_reads() -> None:
    async with ASGIClient(build()) as client:
        hello = (await call(client, rpc("initialize"))).body["result"]
        assert hello["capabilities"] == {"tools": {"listChanged": False}}
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        names = {t["name"] for t in listed}
        assert any("read_note" in n for n in names) and any(
            "search" in n for n in names
        )
        assert not any(
            "add_note" in n or "drop_note" in n or "secret" in n for n in names
        )
        schema = next(t for t in listed if "search" in t["name"])["inputSchema"]
        assert set(schema["properties"]) == {"q", "limit"} and schema["required"] == [
            "q"
        ]
        assert all(t["annotations"]["readOnlyHint"] for t in listed)


async def test_writes_are_exposed_only_when_allowed_and_say_so() -> None:
    async with ASGIClient(build(allow_writes=True)) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        by_name = {t["name"]: t for t in listed}
        add = next(t for n, t in by_name.items() if "add_note" in n)
        drop = next(t for n, t in by_name.items() if "drop_note" in n)
        assert add["annotations"]["readOnlyHint"] is False
        assert drop["annotations"]["destructiveHint"] is True
        assert "body" in add["inputSchema"]["properties"]
        assert "$defs" in add["inputSchema"]


async def test_calls_run_the_real_action_with_the_callers_identity() -> None:
    async with ASGIClient(build(allow_writes=True)) as client:
        names = {
            t["name"]
            for t in (await call(client, rpc("tools/list"))).body["result"]["tools"]
        }
        read = next(n for n in names if "read_note" in n)
        add = next(n for n in names if "add_note" in n)
        search_name = next(n for n in names if "search" in n)
        got = await tool(client, read, note_id="n1")
        assert got["isError"] is False
        assert got["structuredContent"] == {"title": "n1", "owner": "u-editor"}
        found = await tool(client, search_name, q="a b&c", limit=2)
        assert found["structuredContent"] == {"q": "a b&c", "limit": 2}
        made = await tool(client, add, body={"title": "t"})
        assert (
            made["structuredContent"]["owner"] == "u-editor"
            and made["_meta"]["status"] == 201
        )
        invalid = await tool(client, add, body={})
        assert invalid["isError"] is True and invalid["_meta"]["status"] == 422


async def test_permissions_and_credentials_are_the_callers_not_the_tools() -> None:
    async with ASGIClient(build(allow_writes=True)) as client:
        assert (await call(client, rpc("tools/list"), headers=None)).status == 401
        reader_headers = {"authorization": "Bearer reader-token"}
        listed = (await call(client, rpc("tools/list"), headers=reader_headers)).body
        add = next(
            t["name"] for t in listed["result"]["tools"] if "add_note" in t["name"]
        )
        denied = await call(
            client,
            rpc("tools/call", {"name": add, "arguments": {"body": {"title": "t"}}}),
            headers=reader_headers,
        )
        assert denied.body["result"]["_meta"]["status"] == 403
        assert denied.body["result"]["isError"] is True


async def test_arguments_are_checked_and_path_values_cannot_escape() -> None:
    async with ASGIClient(build()) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        read = next(t["name"] for t in listed if "read_note" in t["name"])
        for arguments in ({}, {"note_id": "x", "extra": 1}, {"note_id": {"a": 1}}):
            result = await tool(client, read, **arguments)
            assert result["isError"] is True and "_meta" not in result
        sneaky = await tool(client, read, note_id="../secret")
        assert sneaky["structuredContent"]["title"] == "../secret"  # one segment
        multiple = await tool(client, read, note_id=["one", "two"])
        assert multiple["isError"] is True
        assert "takes one value" in multiple["content"][0]["text"]
        boolean = await tool(
            client,
            next(t["name"] for t in listed if "search" in t["name"]),
            q=True,
        )
        assert boolean["structuredContent"]["q"] == "true"
        unknown = await call(
            client, rpc("tools/call", {"name": "nope", "arguments": {}})
        )
        assert unknown.body["error"]["code"] == -32602
        assert (await call(client, rpc("nothing"))).body["error"]["code"] == -32601


async def test_notifications_bad_json_and_oversized_messages() -> None:
    async with ASGIClient(build()) as client:
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert (await call(client, note)).status == 202
        bad = await client.post(
            "/mcp", body=b"{", headers={**HEADERS, "content-type": "application/json"}
        )
        assert bad.body["error"]["code"] == -32700
        huge = await client.post(
            "/mcp",
            body=b" " * 1_000_001,
            headers={**HEADERS, "content-type": "application/json"},
        )
        assert huge.status == 413


def test_exposure_must_be_explicit() -> None:
    app = Hinoki()
    app.include(read_note)
    with pytest.raises(ExposureError, match="tools"):
        expose_as_mcp(app, tools=[], access=reader)
    with pytest.raises(ExposureError, match="access"):
        expose_as_mcp(app, tools=["*"], access=None)
    assert expose_as_mcp(app, tools=["*"], access=None, public=True)


async def test_the_endpoint_never_exposes_itself_or_matches_nothing() -> None:
    app = Hinoki()
    app.include(read_note)
    app.include(*expose_as_mcp(app, tools=["*"], access=reader))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        assert len(listed) == 1 and "mcp" not in listed[0]["name"]
    other = Hinoki()
    other.include(read_note)
    with pytest.raises(ExposureError, match="no included action"):
        expose_as_mcp(other, tools=["no.such.*"], access=reader)  # fails when built


async def test_browser_style_requests_are_refused() -> None:
    async with ASGIClient(build()) as client:
        message = rpc("tools/list")
        for headers, expected in (
            ({**HEADERS, "content-type": "text/plain"}, 415),
            ({**HEADERS, **JSON, "origin": "http://evil.example"}, 403),
            ({**HEADERS, **JSON, "sec-fetch-site": "cross-site"}, 403),
        ):
            reply = await client.post(
                "/mcp", body=json.dumps(message).encode(), headers=headers
            )
            assert reply.status == expected, headers
        ok = await client.post("/mcp", json=message, headers=HEADERS)
        assert ok.status == 200
    allowed = Hinoki()
    allowed.include(read_note)
    allowed.include(
        *expose_as_mcp(
            allowed, tools=["*"], access=reader, allowed_origins=["http://app.example"]
        )
    )
    async with ASGIClient(allowed) as client:
        trusted = await client.post(
            "/mcp", json=message, headers={**HEADERS, "origin": "http://app.example"}
        )
        assert trusted.status == 200


def test_mcp_path_arguments_must_be_scalar() -> None:
    with pytest.raises(ValueError, match="takes one value"):
        place("/notes/{note_id}", "note_id", "path", ["a", "b"])


def test_module_patterns_select_crud_actions_and_writes_stay_opt_in() -> None:
    declared = crud(
        Memo, path="/memos", read=MemoOut, create=MemoIn, delete=True, access=writer
    )
    app = Hinoki(include=[declared], enforce_rules=False)
    reads = {
        qualified(tool.route) for tool in select(app, [f"{__name__}.*"], False, "/mcp")
    }
    assert reads == {f"{__name__}.MemoCrud.list", f"{__name__}.MemoCrud.retrieve"}
    every = select(app, [f"{__name__}.*"], True, "/mcp")
    assert {tool.route.method for tool in every} == {"GET", "POST", "DELETE"}


async def test_missing_required_tool_body_is_reported_to_the_caller() -> None:
    async with ASGIClient(build(allow_writes=True)) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        create = next(item["name"] for item in listed if "add_note" in item["name"])
        result = await tool(client, create)
        assert result["isError"] is True
        assert result["content"][0]["text"] == "missing argument 'body'"


def test_select_reports_an_action_missing_from_openapi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = Hinoki()
    app.include(public_secret)
    monkeypatch.setattr(app, "openapi", lambda: {"paths": {}})
    with pytest.raises(ExposureError, match="not in the OpenAPI document"):
        select(app, ["*.public_secret"], False, "/mcp")


async def test_invalid_json_decoder_is_reported_as_parse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def decode(body: bytes) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            return json.loads(body)
        raise ValueError

    monkeypatch.setattr("hinoki.ai.mcpapp.decode_json", decode)
    async with ASGIClient(build()) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        calls = 0
        search = next(item["name"] for item in listed if "search" in item["name"])
        result = await tool(client, search, q="x")
    assert "structuredContent" not in result


async def test_non_json_action_output_is_kept_as_text() -> None:
    app = Hinoki()
    app.include(plain_output)
    app.include(*expose_as_mcp(app, tools=["*.plain_output"], access=reader))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        plain = next(item["name"] for item in listed)
        result = await tool(client, plain)
    assert result["content"][0]["text"] == "plain"
    assert "structuredContent" not in result


def test_an_exposure_that_selects_no_allowed_action_fails_when_built() -> None:
    app = Hinoki()
    app.include(add_note)
    with pytest.raises(ExposureError, match="no action matches"):
        expose_as_mcp(app, tools=["*.add_note"], access=writer, allow_writes=False)


async def test_the_nested_request_sees_the_client_and_a_second_mount_is_hidden() -> (
    None
):
    seen: dict[str, Any] = {}

    @http.get("/who", access=reader)
    async def who(request: Request) -> dict[str, str]:
        seen["client"], seen["host"] = request.client, request.headers.get("host")
        return {}

    app = Hinoki()
    app.include(who)
    app.include(*expose_as_mcp(app, tools=["*.who"], access=reader))
    app.include(*expose_as_mcp(app, tools=["*"], access=reader, path="/mcp2"))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        assert len(listed) == 1 and listed[0]["name"].endswith("_who")
        # the in-process client has no peer: the field is forwarded as it is
        result = await tool(client, listed[0]["name"])
        assert result["isError"] is False and seen["client"] is None


async def test_declared_errors_appear_in_the_tool_description() -> None:
    class Gone(Conflict):
        code = "gone_already"

    @http.get("/gone", access=reader, errors=(Gone,))
    async def gone() -> None: ...

    app = Hinoki()
    app.include(gone)
    app.include(*expose_as_mcp(app, tools=["*.gone"], access=reader))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
        assert "May fail with: 409 gone_already" in listed[0]["description"]


async def test_a_typed_error_describes_its_details_in_the_tool_description() -> None:
    class Why(Schema):
        reason: str

    class Typed(Conflict):
        code = "typed_conflict"
        details_schema = Why

    @http.get("/typed", access=reader, errors=(Typed,))
    async def typed() -> None: ...

    app = Hinoki()
    app.include(typed)
    app.include(*expose_as_mcp(app, tools=["*.typed"], access=reader))
    async with ASGIClient(app) as client:
        listed = (await call(client, rpc("tools/list"))).body["result"]["tools"]
    text = "409 typed_conflict (details: list of Why with reason)"
    assert text in listed[0]["description"]


async def test_mcp_envelope_uses_configured_wire_json() -> None:
    app = Hinoki(
        settings=AppSettings(
            response=ResponseSettings(json_separators="spaced", ensure_ascii=True)
        )
    )
    app.include(read_note)
    app.include(*expose_as_mcp(app, tools=["*.read_note"], access=reader))
    async with ASGIClient(app) as client:
        reply = await call(client, rpc("initialize"))
        note = await call(
            client, {"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
    assert reply.status == 200
    assert b'"jsonrpc": "2.0"' in reply.raw
    assert note.status == 202 and note.raw == b""


async def test_a_path_argument_cannot_reach_a_sibling_or_be_decoded_twice() -> None:
    @http.get("/notes/special", access=reader)
    async def special(request: Request) -> NoteOut:
        return NoteOut(title="sibling", owner="nobody")

    app = Hinoki()
    app.include(special, read_note)
    app.include(*expose_as_mcp(app, tools=["*.read_note"], access=reader))
    async with ASGIClient(app) as client:
        name = (await call(client, rpc("tools/list"))).body["result"]["tools"][0][
            "name"
        ]
        empty = await tool(client, name, note_id="")
        assert empty["isError"] is True
        for value in ("special", "a%2Fb", "a b/c"):
            got = await tool(client, name, note_id=value)
            assert got["structuredContent"]["title"] == value
