"""The development MCP's failure-only runners: tests, check and doctor."""

import datetime
from pathlib import Path
from typing import Any

import pytest

from hinoki.ai import devtools
from hinoki.ai.mcp import DevProject, Server
from tests.mcptest import call as raw_call
from tests.mcptest import no_waivers
from tests.projects.rulesapp import create_app, rules

SEEDED = """
def test_passes():
    print("PASSING-OUTPUT-MARKER")


def test_fails():
    assert 1 == 2, "boom request_id=req-1234abcd"


def test_skipped():
    import pytest

    pytest.skip("later")


class TestGroup:
    def test_inner(self):
        raise ValueError("inner " + "x" * 600)
"""


@pytest.fixture
def seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "seeded_test.py").write_text(SEEDED)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def call(server: Server, name: str, **arguments: Any) -> dict[str, Any]:
    result: dict[str, Any] = raw_call(server, name, **arguments)["result"]
    data: dict[str, Any] = result["structuredContent"]
    return data


def make_server(tmp_path: Path, tests: bool) -> Server:
    project = DevProject(
        create_app(),
        rules,
        waivers=no_waivers(tmp_path),
        today=datetime.date(2026, 11, 13),
        tests=tests,
        target="tests.projects.rulesapp:create_app",
        rules_spec="tests.projects.rulesapp:rules",
    )
    return Server(project)


def run(seeded: Path, **arguments: Any) -> dict[str, Any]:
    return call(make_server(seeded, True), "run_tests", **arguments)


def test_run_tests_returns_only_failures_with_counts(seeded: Path) -> None:
    result = run(seeded, selectors=["seeded_test.py"])
    assert result["counts"] == {"passed": 1, "failed": 2, "skipped": 1}
    assert result["ok"] is False
    assert result["truncated"] is False
    assert "PASSING-OUTPUT-MARKER" not in str(result)
    first, second = result["failures"]
    assert first["id"] == "seeded_test.py::test_fails"
    assert first["file"].endswith("seeded_test.py")
    assert first["line"] == 7
    assert first["request_id"] == "req-1234abcd"
    assert second["id"] == "seeded_test.py::TestGroup::test_inner"
    assert second["request_id"] is None
    assert len(second["message"]) <= devtools.MAX_MESSAGE


def test_run_tests_filters_by_keyword_and_reports_success(seeded: Path) -> None:
    result = run(seeded, keyword="passes")
    assert result["ok"] is True
    assert result["failures"] == []
    assert result["counts"]["passed"] == 1


def test_run_tests_rejects_options_and_paths_outside_the_project(
    seeded: Path,
) -> None:
    for arguments in (
        {"selectors": ["--co"]},
        {"selectors": ["../outside_test.py"]},
        {"selectors": ["missing_test.py"]},
        {"keyword": "-x"},
        {"timeout": 0},
        {"timeout": devtools.MAX_TIMEOUT + 1},
    ):
        result = run(seeded, **arguments)
        assert "error" in result, arguments


def test_run_tests_stops_a_run_that_exceeds_the_timeout(seeded: Path) -> None:
    (seeded / "slow_test.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(30)\n"
    )
    result = run(seeded, selectors=["slow_test.py"], timeout=2)
    assert result["ok"] is False
    assert "timed out" in result["error"]
    assert result["truncated"] is True


def test_run_tests_reports_a_run_without_a_report(seeded: Path) -> None:
    (seeded / "broken_test.py").write_text("import os\nos._exit(3)\n")
    result = run(seeded, selectors=["broken_test.py"])
    assert result["ok"] is False
    assert result["error"] == "pytest produced no report"


def test_failures_beyond_the_size_cap_are_dropped_and_flagged() -> None:
    many = [{"id": f"t{i}", "message": "x" * 300} for i in range(200)]
    kept, cut = devtools.fit_reply(many)
    assert cut is True
    assert len(kept) < len(many)
    assert devtools.fit_reply(many[:2]) == (many[:2], False)


def test_run_tests_is_offered_only_when_enabled(tmp_path: Path) -> None:
    def names(server: Server) -> set[str]:
        listing = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listing is not None
        return {tool["name"] for tool in listing["result"]["tools"]}

    assert "run_tests" not in names(make_server(tmp_path, False))
    assert {"run_tests", "run_check", "run_doctor"} <= names(
        make_server(tmp_path, True)
    )
    assert "tests are off" in call(make_server(tmp_path, False), "run_tests")["error"]


def test_run_check_keeps_only_failing_diagnostics(tmp_path: Path) -> None:
    result = call(make_server(tmp_path, False), "run_check")
    assert result["ok"] is False
    assert {d["rule"] for d in result["diagnostics"]} == {"HNK-ACC-001", "HNK-TXN-001"}
    assert all(
        set(item) <= {"rule", "subject", "location", "message", "fix"}
        for item in result["diagnostics"]
    )


def test_run_doctor_lists_only_failed_checks(tmp_path: Path) -> None:
    result = call(make_server(tmp_path, False), "run_doctor")
    assert result["ok"] is (result["failed"] == 0)
    assert all("id" in item for item in result["checks"])
