"""The development MCP server: protocol, tools and isolation."""

import argparse
import contextlib
import datetime
import io
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import API, Access, Hinoki, http
from hinoki.ai import mcp
from hinoki.ai.mcp import DevProject, Server, serve
from hinoki.ai.proposals import ProposalError, propose
from hinoki.cli.routes import list_routes
from hinoki.http import Request
from hinoki.modules import Module, ModuleContext
from hinoki.orm import Model, field
from tests.projects import rulesapp
from tests.projects.rulesapp import create_app, rules
from tests.providers import TokenAuth

TODAY = datetime.date(2026, 11, 13)


class DescribedModel(Model, table="mcp_described_models"):
    id: int = field(primary_key=True)
    name: str


@http.get("/protected", access=Access(auth=TokenAuth(), permissions=["read"]))
def protected(request: Request) -> dict[str, bool]:
    return {"ok": True}


def no_waivers(tmp_path: Path) -> Path:
    """An explicit, empty waiver file: a named file must exist."""
    empty = tmp_path / "none.toml"
    empty.write_text("")
    return empty


@pytest.fixture
def server(tmp_path: Path) -> Server:
    project = DevProject(create_app(), rules, waivers=no_waivers(tmp_path), today=TODAY)
    return Server(project)


def call(server: Server, name: str, **arguments: Any) -> dict[str, Any]:
    answer = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert answer is not None
    return answer


def test_initialize_negotiates_a_known_protocol_version(server: Server) -> None:
    for asked, given in (("2024-11-05", "2024-11-05"), ("1999-01-01", "2025-06-18")):
        answer = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": asked},
            }
        )
        assert answer is not None
        result = answer["result"]
        assert result["protocolVersion"] == given
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"]["name"] == "hinoki-dev"


def test_notifications_get_no_answer_and_ping_works(server: Server) -> None:
    assert (
        server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    )
    assert server.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }


def test_tools_are_listed_as_read_only(server: Server) -> None:
    answer = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    assert answer is not None
    tools = {t["name"]: t for t in answer["result"]["tools"]}
    assert set(tools) == {
        "inspect_project",
        "list_rules",
        "explain_action",
        "explain_error",
        "check_project",
        "propose_model",
        "recent_requests",
        "run_check",
        "run_doctor",
    }
    assert all(t["annotations"]["readOnlyHint"] for t in tools.values())
    assert tools["explain_action"]["inputSchema"]["required"] == ["action"]


def test_inspect_project_describes_actions(server: Server) -> None:
    result = call(server, "inspect_project")["result"]
    data = result["structuredContent"]
    assert (result["isError"], data["tool_version"], data["rules"]) == (False, 1, 2)
    ids = {a["id"]: a for a in data["actions"]}
    create = ids["tests.projects.rulesapp.create"]
    assert (create["method"], create["path"], create["access"]) == (
        "POST",
        "/items",
        None,
    )
    assert create["location"].startswith("tests/projects/rulesapp.py:")
    assert json.loads(result["content"][0]["text"]) == data


def test_describe_access_and_models_are_structured() -> None:
    app = Hinoki()
    app.include(protected)
    action = mcp.describe_action(app.routes[0])
    assert action["access"] == {"provider": "TokenAuth", "permissions": ["read"]}
    model = mcp.describe_model(DescribedModel)
    assert model["table"] == "mcp_described_models"
    assert model["columns"] == {"id": "<class 'int'>", "name": "<class 'str'>"}
    assert model["many_to_many"] == {}


def test_propose_model_tool_returns_proposals_and_translates_errors(
    server: Server,
) -> None:
    project = server.project
    args = {"name": "Article", "fields": [{"name": "title", "type": "str"}]}
    assert "class Article(Model" in mcp.tool_propose_model(project, args)["source"]
    with pytest.raises(mcp.ToolFailure, match="plain ASCII identifier"):
        mcp.tool_propose_model(project, {"name": "bad name", "fields": []})


def test_action_lookup_reports_ambiguous_short_names() -> None:
    class First(API):
        @http.get("/first")
        def listing(self) -> dict[str, bool]:
            return {"ok": True}

    class Second(API):
        @http.get("/second")
        def listing(self) -> dict[str, bool]:
            return {"ok": True}

    app = Hinoki()
    app.include(First, Second)
    project = DevProject(app, rules)
    with pytest.raises(mcp.ToolFailure, match="is ambiguous"):
        project.find("listing")


def test_explain_error_validates_codes_and_describes_enabled_rules(
    server: Server,
) -> None:
    with pytest.raises(mcp.ToolFailure, match="must be an error code"):
        mcp.tool_explain_error(server.project, {"code": ""})
    result = mcp.tool_explain_error(server.project, {"code": "HNK-ACC-001"})
    assert result["kind"] == "rule"
    with pytest.raises(mcp.ToolFailure, match="unknown code"):
        mcp.tool_explain_error(server.project, {"code": "unknown-code"})


def test_answer_line_contains_unexpected_tool_failures(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_message: Any) -> dict[str, Any]:
        raise RuntimeError("secret")

    monkeypatch.setattr(server, "handle", broken)
    assert mcp.answer_line(server, '{"jsonrpc":"2.0","id":3}') == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {"code": -32603, "message": "internal error"},
    }


def test_run_mcp_reports_invalid_targets_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def invalid_target(_target: str) -> Hinoki:
        raise ValueError("bad target")

    monkeypatch.setattr("hinoki.ai.mcp.build_app", invalid_target)
    args = argparse.Namespace(target="missing:app")
    assert mcp.run_mcp(args) == 2
    assert "bad target" in capsys.readouterr().err


def test_run_mcp_restores_stdout_after_serving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protocol = io.StringIO()
    diagnostics = io.StringIO()
    monkeypatch.setattr(sys, "stdout", protocol)
    monkeypatch.setattr(sys, "stderr", diagnostics)
    monkeypatch.setattr("hinoki.ai.mcp.build_app", lambda _target: Hinoki())
    monkeypatch.setattr("hinoki.ai.mcp.build_rules", lambda _rules, _app: rules)
    monkeypatch.setattr("hinoki.ai.mcp.default_packages", lambda _target: ())

    def serve_once(_server: Server, _source: Any, sink: Any) -> None:
        assert sys.stdout is diagnostics
        assert sink is protocol

    monkeypatch.setattr("hinoki.ai.mcp.serve", serve_once)
    args = argparse.Namespace(
        target="tests.projects.rulesapp:create_app",
        rules=None,
        package=None,
        models=None,
        waivers=None,
        scenarios="off",
        requests=None,
    )
    assert mcp.run_mcp(args) == 0
    assert sys.stdout is protocol


def test_problem_of_rejects_boolean_request_ids() -> None:
    assert mcp.problem_of({"id": True, "method": "ping"}) == (
        None,
        -32600,
        "id must be a string or an integer",
    )


def test_list_rules_reports_waivers_read_only(tmp_path: Path) -> None:
    waivers = tmp_path / "w.toml"
    waivers.write_text(
        '[[waiver]]\nrule="HNK-ACC-001"\ntarget="tests.projects.*"\nreason="r"\nowner="o"\n'
    )
    server = Server(DevProject(create_app(), rules, waivers=waivers, today=TODAY))
    data = call(server, "list_rules")["result"]["structuredContent"]
    assert [r["id"] for r in data["rules"]] == ["HNK-ACC-001", "HNK-TXN-001"]
    assert data["waivers"][0]["owner"] == "o"
    assert waivers.read_text().count("waiver") == 1  # nothing was written


WAIVE_RULESAPP = "".join(
    f'[[waiver]]\nrule="{rule}"\ntarget="tests.projects.rulesapp.*"\n'
    'reason="r"\nowner="o"\n'
    for rule in ("HNK-ACC-001", "HNK-TXN-001")
)


def ruled_app(waivers: Path | None = None) -> Hinoki:
    app = Hinoki(rules=rules, waivers=waivers)
    app.include(rulesapp.health, rulesapp.create)
    return app


def test_scenarios_start_the_app_with_the_waivers_check_project_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)  # no hinoki-rules.toml here
    waivers = tmp_path / "w.toml"
    waivers.write_text(WAIVE_RULESAPP)
    project = DevProject(
        ruled_app(), rules, waivers=waivers, today=TODAY, scenarios="read"
    )
    server = Server(project)
    assert call(server, "check_project")["result"]["structuredContent"]["ok"]
    ran = call(server, "run_scenario", path="/health")["result"]
    assert not ran["isError"]
    assert ran["structuredContent"]["status"] == 200


def test_the_app_declared_waiver_file_is_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    waivers = tmp_path / "w.toml"
    waivers.write_text(WAIVE_RULESAPP)
    server = Server(DevProject(ruled_app(waivers), rules, today=TODAY))
    assert call(server, "check_project")["result"]["structuredContent"]["ok"]
    listed = call(server, "list_rules")["result"]["structuredContent"]
    assert listed["waiver_file"]["path"] == str(waivers.resolve())


def test_a_named_waiver_file_that_is_missing_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.toml"
    server = Server(DevProject(create_app(), rules, waivers=missing, today=TODAY))
    result = call(server, "check_project")["result"]
    assert result["isError"]
    assert "does not exist" in result["structuredContent"]["error"]
    monkeypatch.setattr("hinoki.ai.mcp.serve", lambda *_: None)
    args = argparse.Namespace(
        target="tests.projects.rulesapp:create_app",
        rules=None,
        package=None,
        models=None,
        waivers=str(missing),
        scenarios="off",
        requests=None,
    )
    assert mcp.run_mcp(args) == 2
    assert "does not exist" in capsys.readouterr().err


def test_explain_action_includes_the_rules_that_concern_it(server: Server) -> None:
    data = call(server, "explain_action", action="create")["result"][
        "structuredContent"
    ]
    assert data["id"] == "tests.projects.rulesapp.create"
    assert data["signature"].startswith("(request:")
    assert data["operation"]["responses"]
    assert sorted(d["rule"] for d in data["diagnostics"]) == [
        "HNK-ACC-001",
        "HNK-TXN-001",
    ]
    unknown = call(server, "explain_action", action="nope")["result"]
    assert (
        unknown["isError"]
        and "no action named" in unknown["structuredContent"]["error"]
    )
    missing = call(server, "explain_action")["result"]
    assert missing["isError"]


def test_check_project_matches_the_cli_and_validates_input(server: Server) -> None:
    data = call(server, "check_project")["result"]["structuredContent"]
    assert (data["ok"], data["failing"]) == (False, 3)
    assert {d["status"] for d in data["diagnostics"]} == {"violated"}
    startup = call(server, "check_project", phase="startup")["result"][
        "structuredContent"
    ]
    assert startup["failing"] == 3
    static = call(server, "check_project", phase="static")["result"][
        "structuredContent"
    ]
    assert (static["ok"], static["diagnostics"]) == (True, [])
    bad = call(server, "check_project", phase="runtime")["result"]
    assert bad["isError"]


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ([], -32600),
        ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
        ({"jsonrpc": "2.0", "id": 1}, -32600),
        ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": 3}, -32602),
        ({"jsonrpc": "2.0", "id": 1, "method": "nope"}, -32601),
        (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "x"},
            },
            -32602,
        ),
        (
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_rules", "arguments": 3},
            },
            -32602,
        ),
    ],
)
def test_protocol_faults_are_json_rpc_errors(
    server: Server, message: Any, code: int
) -> None:
    answer = server.handle(message)
    assert answer is not None
    assert answer["error"]["code"] == code


def test_a_crashing_tool_is_an_error_result_without_a_traceback(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*_: Any) -> dict[str, Any]:
        raise RuntimeError("boom")

    description, schema, _ = mcp.TOOLS["list_rules"]
    monkeypatch.setitem(mcp.TOOLS, "list_rules", (description, schema, explode))
    result = call(server, "list_rules")["result"]
    assert result["isError"]
    assert (
        result["structuredContent"]["error"]
        == "RuntimeError (details on the server's stderr)"
    )
    assert "Traceback" not in json.dumps(result)


def test_the_stdio_loop_answers_each_line_and_survives_bad_input(
    server: Server,
) -> None:
    lines = [
        '{"jsonrpc": "2.0", "id": 1, "method": "ping"}',
        "",
        "not json",
        '{"jsonrpc": "2.0", "method": "notifications/initialized"}',
        '{"jsonrpc": "2.0", "id": 2, "method": "tools/list"}',
    ]
    out = io.StringIO()
    serve(server, io.StringIO("\n".join(lines) + "\n"), out)
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [a["id"] for a in answers] == [1, None, 2]
    assert answers[1]["error"]["code"] == -32700


def test_stdio_framing_is_one_ascii_line_per_message(server: Server) -> None:
    ids = ["é😀", "a\nb", "\u2028"]
    lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": "ping"}) for i in ids]
    out = io.StringIO()
    serve(server, io.StringIO("\n".join(lines) + "\n"), out)
    written = out.getvalue().splitlines()
    assert len(written) == len(ids)
    assert all(line.isascii() for line in written)
    assert [json.loads(line)["id"] for line in written] == ids


def test_the_command_serves_over_real_pipes(tmp_path: Path) -> None:
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "hinoki",
            "mcp",
            "tests.projects.rulesapp:create_app",
        ],
        input=request + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0
    assert json.loads(done.stdout)["result"]["tools"]
    failed = subprocess.run(
        [sys.executable, "-m", "hinoki", "mcp", "tests.projects.nope:x"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert failed.returncode == 2
    assert failed.stdout == ""


def test_the_production_runtime_never_imports_the_development_server() -> None:
    code = (
        "import sys, hinoki, hinoki.runtime.asgi\n"
        "from hinoki import Hinoki\n"
        "Hinoki().asgi()\n"
        "print('hinoki.ai.mcp' in sys.modules)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() == "False"


VERBS = {"list", "get", "create", "update", "delete"}


def test_propose_model_generates_source_that_imports_and_registers() -> None:
    result = propose(
        "Article",
        None,
        [
            {"name": "title", "type": "str", "max_length": 80, "unique": True},
            {"name": "views", "type": "int"},
            {"name": "note", "type": "str", "nullable": True},
        ],
    )
    space: dict[str, object] = {}
    exec(compile(result["source"], "<proposal>", "exec"), space)  # noqa: S102
    app = Hinoki()
    app.include(
        *[v for k, v in space.items() if k.endswith("_article") or "articles" in k]  # type: ignore[arg-type]
    )
    assert len(app.routes) == 5
    assert "TODO: add access" in result["source"]
    assert "id: UUID = pk(default_factory=uuid4)" in result["source"]
    assert "primary_key" not in result["source"]
    assert not any("--models" in step for step in result["next_steps"])
    for bad in (
        {"name": "id"},
        {"name": "Title"},
        {"name": "x", "type": "blob"},
        {"name": "class"},
        {"name": "n", "type": "int", "max_length": 5},
    ):
        with pytest.raises(ProposalError):
            propose("Article", None, [bad])
    with pytest.raises(ProposalError):
        propose("article", None, [{"name": "x"}])
    with pytest.raises(ProposalError):
        propose("A", "bad table", [{"name": "x"}])


def scenario_server(tmp_path: Path, mode: str) -> Server:
    project = DevProject(
        create_app(),
        rules,
        waivers=no_waivers(tmp_path),
        today=TODAY,
        scenarios=mode,
    )
    return Server(project)


def test_run_scenario_is_hidden_and_refused_unless_enabled(
    server: Server, tmp_path: Path
) -> None:
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    assert "run_scenario" not in {t["name"] for t in listed["result"]["tools"]}
    refused = call(server, "run_scenario", path="/health")["result"]
    assert refused["isError"] and "off" in refused["structuredContent"]["error"]
    enabled = scenario_server(tmp_path, "read")
    answer = enabled.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert answer is not None
    tool = next(t for t in answer["result"]["tools"] if t["name"] == "run_scenario")
    assert tool["annotations"]["readOnlyHint"] is False  # it runs real handlers


def test_run_scenario_runs_a_get_and_refuses_unsafe_requests(tmp_path: Path) -> None:
    server = scenario_server(tmp_path, "read")
    ok = call(server, "run_scenario", path="/health")["result"]
    assert not ok["isError"]
    assert ok["structuredContent"]["status"] == 200
    missing = call(server, "run_scenario", path="/nope")["result"]["structuredContent"]
    assert missing["status"] == 404
    for bad in (
        {"method": "POST", "path": "/items"},
        {"path": "health"},
        {"path": "/health?x=1"},
        {"path": "/health", "headers": {"Host": "evil"}},
        {"path": "/health", "headers": {"x": "a\r\nb: c"}},
        {"method": "TRACE", "path": "/health"},
    ):
        result = call(server, "run_scenario", **bad)["result"]
        assert result["isError"], bad


def test_run_scenario_write_mode_allows_other_methods(tmp_path: Path) -> None:
    server = scenario_server(tmp_path, "write")
    result = call(server, "run_scenario", method="POST", path="/items", json={})
    assert result["result"]["structuredContent"]["status"] in {200, 201, 401, 403, 422}


class Failing(Module):
    name = "failing"

    @contextlib.asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        raise RuntimeError("could not connect to postgres://user:s3cret@db/prod")
        yield


def test_a_failing_startup_returns_an_error_without_hanging_or_leaking(
    tmp_path: Path,
) -> None:
    app = create_app()
    app.install(Failing())
    project = DevProject(
        app, rules, waivers=no_waivers(tmp_path), today=TODAY, scenarios="read"
    )
    result = call(Server(project), "run_scenario", path="/health")["result"]
    assert result["isError"]
    assert "s3cret" not in json.dumps(result)


def test_scenario_input_hygiene_and_honest_annotations(tmp_path: Path) -> None:
    server = scenario_server(tmp_path, "read")
    for bad in (
        {"method": ["GET"], "path": "/health"},
        {"method": "get", "path": "/health"},
        {"path": "/health", "query": "a=1\r\nX: y"},
        {"path": "/health", "query": "a#b"},
        {"path": "/health", "headers": {"a b": "x"}},
        {"path": "/health", "headers": {"é": "x"}},
    ):
        assert call(server, "run_scenario", **bad)["result"]["isError"], bad
    listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert listed is not None
    tool = next(t for t in listed["result"]["tools"] if t["name"] == "run_scenario")
    assert tool["annotations"]["readOnlyHint"] is False


def test_propose_model_rejects_odd_inputs() -> None:
    for bad in (
        {"name": "x", "type": ["str"]},
        {"name": "x", "unique": "false"},
        {"name": "x", "max_length": 10**5000},
        {"name": "x", "max_length": True},
        {"name": "datetime"},
        {"name": "_hidden"},
        {"name": "é"},
        {"name": "a" * 65},
        {"name": "dump"},
    ):
        with pytest.raises(ProposalError):
            propose("Article", None, [bad])
    for model in ("Model", "UUID", "Schema", "\uff21rticle"):
        with pytest.raises(ProposalError):
            propose(model, None, [{"name": "x"}])


def test_explain_error_knows_builtin_rules_and_more_codes(server: Server) -> None:
    for code in ("HNK-API-001", "HNK-SCH-001", "conflict", "ge", "unique_conflict"):
        result = call(server, "explain_error", code=code)["result"]
        assert not result["isError"], code
        assert result["structuredContent"]["meaning"]


def load(source: str) -> list[object]:
    space: dict[str, object] = {}
    exec(compile(source, "<proposal>", "exec"), space)  # noqa: S102
    return [v for k, v in space.items() if k.split("_")[0] in VERBS]


def test_propose_model_with_an_owner_scopes_every_query_and_paginates() -> None:
    result = propose(
        "Bookmark",
        "bookmarks",
        [{"name": "url", "max_length": 500}, {"name": "tags", "nullable": True}],
        owner="Member",
        unique_together=[["owner_id", "url"]],
    )
    source = result["source"]
    assert source.count("owner_id=caller.user.id") >= 5
    assert "unique=[['owner_id', 'url']]" in source
    assert "PageNumberPagination" in source and "access=member_only" in source
    assert "TODO: add access" not in source
    compile(source, "<proposal>", "exec")
    with pytest.raises(ProposalError):
        propose("Article", None, [{"name": "x"}], path="/Bad Path")
    with pytest.raises(ProposalError):
        propose("Article", None, [{"name": "x"}], unique_together=[["nope"]])
    with pytest.raises(ProposalError):
        propose("Article", None, [{"name": "owner_id"}], owner="Member")


@pytest.mark.parametrize("groups", ["not-a-list", [[]], [["x", 1]], [["x"], []]])
def test_propose_model_rejects_malformed_unique_groups(groups: object) -> None:
    with pytest.raises(ProposalError, match="unique_together is a list"):
        propose("Article", None, [{"name": "x"}], unique_together=groups)


def test_propose_model_rejects_duplicate_or_empty_fields() -> None:
    with pytest.raises(ProposalError, match="fields is a list"):
        propose("Article", None, [])
    with pytest.raises(ProposalError, match="field names must be unique"):
        propose("Article", None, [{"name": "title"}, {"name": "title"}])
    with pytest.raises(ProposalError, match="each field is an object"):
        propose("Article", None, [None])


def test_propose_model_rejects_non_class_owner_and_uses_explicit_names() -> None:
    with pytest.raises(ProposalError, match="owning model class name"):
        propose("Article", None, [{"name": "title"}], owner="member")

    result = propose("Article", "articles_v2", [{"name": "title"}], path="/articles/v2")
    assert 'table="articles_v2"' in result["source"]
    assert '"/articles/v2"' in result["source"]


def test_recent_requests_filters_the_recorded_file(tmp_path: Path) -> None:
    file = tmp_path / "requests.jsonl"
    lines = [
        {"path": "/a", "status": 200},
        {"path": "/b", "status": 500},
        {"path": "/b/x", "status": 404},
    ]
    file.write_text("".join(json.dumps(item) + "\n" for item in lines))
    project = DevProject(
        create_app(), rules, waivers=no_waivers(tmp_path), requests=file
    )
    tool = Server(project)
    found = call(tool, "recent_requests", status_min=400, path_contains="/b")
    paths = [r["path"] for r in found["result"]["structuredContent"]["requests"]]
    assert paths == ["/b", "/b/x"]
    last = call(tool, "recent_requests", limit=1)
    assert last["result"]["structuredContent"]["requests"][0]["path"] == "/b/x"
    for bad in ({"limit": 0}, {"status_min": "x"}, {"path_contains": 1}):
        assert call(tool, "recent_requests", **bad)["result"]["isError"]


def test_recent_requests_explains_a_missing_file(
    server: Server, tmp_path: Path
) -> None:
    project = DevProject(
        create_app(),
        rules,
        waivers=no_waivers(tmp_path),
        requests=tmp_path / "no.jsonl",
    )
    data = call(Server(project), "recent_requests")["result"]["structuredContent"]
    assert data["requests"] == [] and "recent_requests" in data["note"]


def test_mcp_action_lanes_match_routes_json(
    server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(path="", method="", lanes=True, format="json")
    assert list_routes(server.project.app, args) == 0
    cli_routes = json.loads(capsys.readouterr().out)
    actions = call(server, "inspect_project")["result"]["structuredContent"]["actions"]
    for action in actions:
        expected = next(row for row in cli_routes if row["handler"] == action["id"])
        detail = call(server, "explain_action", action=action["id"])
        described = detail["result"]["structuredContent"]
        for key in ("lane", "lane_mode", "lane_reason", "lane_blockers"):
            assert action[key] == described[key] == expected[key]
        assert "lane_summary" in described
        assert "access_inherited" in described
        assert "check_host" in described
        by_method_path = call(
            server, "explain_action", action=f"{action['method']}:{action['path']}"
        )
        assert by_method_path["result"]["structuredContent"]["id"] == action["id"]
    assert any(action["lane_blockers"] for action in actions)
