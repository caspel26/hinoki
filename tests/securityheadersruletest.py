"""Tests for HNK-SEC-001 (``rules.Actions.require_security_headers``)."""

from __future__ import annotations

import json

import pytest

from hinoki import Hinoki, Mount, http, rules
from hinoki.__main__ import main as cli_main
from hinoki.rules import Project, RuleSet
from hinoki.settings import AppSettings, SecurityHeader, SecuritySettings


@http.get("/ok")
async def ok_route() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/no-sec", security_headers=False)
async def no_sec_route() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/no-rid", request_id=False)
async def no_rid_route() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/neither", security_headers=False, request_id=False)
async def neither_route() -> dict[str, str]:
    return {"ok": "yes"}


def test_default_settings_and_routes_produce_no_findings() -> None:
    app = Hinoki(include=[ok_route])
    found = RuleSet(rules.Actions.require_security_headers()).run(Project(app))
    assert found == []


def test_route_opt_outs_report_hnk_sec_001_with_actionable_fix() -> None:
    app = Hinoki(include=[ok_route, no_sec_route, no_rid_route, neither_route])
    found = RuleSet(rules.Actions.require_security_headers()).run(Project(app))
    by_path = {item.message.split()[1]: item for item in found}
    assert set(by_path) == {"/no-sec", "/no-rid", "/neither"}
    assert all(item.rule_id == "HNK-SEC-001" for item in found)
    assert "security_headers=False" in by_path["/no-sec"].fix
    assert "request_id=False" in by_path["/no-rid"].fix
    assert "security_headers=False" in by_path["/neither"].fix
    assert "request_id=False" in by_path["/neither"].fix


def test_mount_excluded_headers_and_override_to_empty() -> None:
    class ExcludedSettings(AppSettings):
        security: SecuritySettings = SecuritySettings(
            excluded_headers=(SecurityHeader.X_FRAME_OPTIONS,)
        )

    app = Hinoki(
        settings=ExcludedSettings(),
        include=[
            Mount("/global", ok_route),
            Mount("/restored", ok_route, excluded_security_headers=()),
            Mount(
                "/mounted",
                ok_route,
                excluded_security_headers=(SecurityHeader.REFERRER_POLICY,),
            ),
        ],
    )
    found = RuleSet(rules.Actions.require_security_headers()).run(Project(app))
    by_path = {item.message.split()[1]: item for item in found}
    assert set(by_path) == {"/global/ok", "/mounted/ok"}
    assert "SecuritySettings.excluded_headers" in by_path["/global/ok"].fix
    assert "excluded_security_headers" in by_path["/mounted/ok"].fix


def test_frame_options_none_and_status_exclusions_are_reported() -> None:
    class LooseSecurity(AppSettings):
        security: SecuritySettings = SecuritySettings(
            frame_options=None,
            status_exclusions=(404,),
            status_excluded_headers=(SecurityHeader.X_FRAME_OPTIONS,),
        )

    app = Hinoki(settings=LooseSecurity(), include=[ok_route])
    found = RuleSet(rules.Actions.require_security_headers()).run(Project(app))
    assert len(found) == 2
    assert all(item.rule_id == "HNK-SEC-001" for item in found)
    fixes = " | ".join(item.fix for item in found)
    assert "SecuritySettings.frame_options" in fixes
    assert "status_exclusions" in fixes


def test_except_exempts_matching_routes() -> None:
    app = Hinoki(include=[no_sec_route, no_rid_route])
    rule = rules.Actions.require_security_headers(except_=("*no_sec_route",))
    found = RuleSet(rule).run(Project(app))
    assert len(found) == 1
    assert "/no-rid" in found[0].message


def test_hinoki_check_cli_reports_hnk_sec_001_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = cli_main(
        [
            "check",
            "tests.securityheadersruletest:cli_app",
            "--format",
            "json",
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    rules_found = [item["rule"] for item in payload["diagnostics"]]
    assert rules_found == ["HNK-SEC-001"]
    assert "security_headers=False" in payload["diagnostics"][0]["fix"]


cli_app = Hinoki(
    include=[ok_route, no_sec_route],
    rules=RuleSet(rules.Actions.require_security_headers()),
)


unenforced_app = Hinoki(
    include=[ok_route, no_sec_route, neither_route],
    rules=RuleSet(rules.Actions.require_return_type()),
)


def test_check_points_unenforced_opt_outs_at_hnk_sec_001(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli_main(["check", "tests.securityheadersruletest:unenforced_app"]) == 0
    captured = capsys.readouterr()
    assert "Header opt-outs:" in captured.out
    assert "note: 2 action(s) turn off security headers or the request id" in (
        captured.err
    )
    assert "rules.Actions.require_security_headers(except_=[" in captured.err
    assert "'tests.securityheadersruletest.no_sec_route'" in captured.err
    assert "'tests.securityheadersruletest.neither_route'" in captured.err


def test_check_adds_no_note_when_hnk_sec_001_runs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_main(["check", "tests.securityheadersruletest:cli_app"])
    assert "require_security_headers" not in capsys.readouterr().err
