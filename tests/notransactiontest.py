"""``atomic=db.NoTransaction("why")``: a write action that holds no transaction on
purpose says so on the route, passes ``HNK-TXN-001`` and is listed by
``hinoki check``."""

from __future__ import annotations

import json

import pytest

from hinoki import API, Hinoki, RouteGroup, db, http
from hinoki.__main__ import main
from hinoki.rules import Project, RuleSet, Transactions

REASON = "calls a remote service; writes use db.atomic()"


@http.post("/charge", atomic=db.NoTransaction(REASON))
async def charge() -> dict[str, str]:
    return {}


@http.post("/plain", atomic=False)
async def plain() -> dict[str, str]:
    return {}


grouped = RouteGroup("/g", atomic=True)


@grouped.post("/remote", atomic=db.NoTransaction(REASON))
async def remote() -> dict[str, str]:
    return {}


class Calls(API, path="/calls", atomic=True):
    @http.delete("/session", atomic=db.NoTransaction(REASON))
    async def session(self) -> dict[str, str]:
        return {}


app = Hinoki(include=[charge, grouped, Calls])


def test_the_action_runs_without_a_transaction_and_keeps_the_reason() -> None:
    assert [(r.atomic, r.no_transaction_reason) for r in app.routes] == [
        (False, REASON)
    ] * 3


def test_the_rule_accepts_a_reason_and_still_reports_a_bare_false() -> None:
    rules = RuleSet(Transactions.require_atomic())
    assert list(rules.run(Project(app))) == []
    reported = list(rules.run(Project(Hinoki(include=[plain]))))
    assert [d.rule_id for d in reported] == ["HNK-TXN-001"]
    assert "NoTransaction" in reported[0].fix


@pytest.mark.parametrize("reason", ["", "short", "two\nlines of reason", "x" * 201])
def test_a_reason_is_one_meaningful_line(reason: str) -> None:
    with pytest.raises(ValueError, match="reason"):
        db.NoTransaction(reason)


def test_it_is_not_a_class_or_group_default() -> None:
    with pytest.raises(ValueError, match="True or False"):
        RouteGroup("/x", atomic=db.NoTransaction(REASON))  # type: ignore[arg-type]


def test_check_and_routes_list_the_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["check", "tests.notransactiontest:app", "--format", "json"]) == 0
    listed = json.loads(capsys.readouterr().out)["without_transaction"]
    assert [(i["path"], i["reason"]) for i in listed] == [
        ("/charge", REASON),
        ("/g/remote", REASON),
        ("/calls/session", REASON),
    ]
    assert main(["check", "tests.notransactiontest:app"]) == 0
    assert "Actions without a transaction:" in capsys.readouterr().out
    assert main(["routes", "tests.notransactiontest:app", "--format", "json"]) == 0
    routes = json.loads(capsys.readouterr().out)
    assert {r["no_transaction_reason"] for r in routes} == {REASON}
