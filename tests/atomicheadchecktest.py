"""``hinoki check`` lists atomic GET actions that explicitly answer ``HEAD``."""

from __future__ import annotations

import json

import pytest

from hinoki import Hinoki, db, http
from hinoki.__main__ import main

REASON = "writes to an external service outside a transaction"


@http.get("/atomic-on", atomic=True, head=True)
async def atomic_on() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/atomic-default", atomic=True)
async def atomic_default() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/notxn-on", atomic=db.NoTransaction(REASON), head=True)
async def notxn_on() -> dict[str, str]:
    return {"ok": "yes"}


@http.get("/plain")
async def plain() -> dict[str, str]:
    return {"ok": "yes"}


def app_with_atomic_head() -> Hinoki:
    return Hinoki(include=[atomic_on, atomic_default, plain])


def app_with_notxn_head() -> Hinoki:
    return Hinoki(include=[notxn_on, plain])


def app_clean() -> Hinoki:
    return Hinoki(include=[atomic_default, plain])


def test_check_lists_atomic_get_answering_head(
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = "tests.atomicheadchecktest:app_with_atomic_head"
    assert main(["check", target, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["atomic_get_head"] == [
        {
            "method": "GET",
            "path": "/atomic-on",
            "handler": "tests.atomicheadchecktest.atomic_on",
        }
    ]
    assert main(["check", target]) == 0
    out = capsys.readouterr().out
    assert (
        "Atomic GET actions answering HEAD:\n"
        "  GET /atomic-on (tests.atomicheadchecktest.atomic_on)"
    ) in out


def test_check_lists_no_transaction_get_answering_head(
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = "tests.atomicheadchecktest:app_with_notxn_head"
    assert main(["check", target, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["atomic_get_head"] == [
        {
            "method": "GET",
            "path": "/notxn-on",
            "handler": "tests.atomicheadchecktest.notxn_on",
        }
    ]
    assert main(["check", target]) == 0
    out = capsys.readouterr().out
    assert (
        "Atomic GET actions answering HEAD:\n"
        "  GET /notxn-on (tests.atomicheadchecktest.notxn_on)"
    ) in out


def test_check_omits_atomic_get_head_section_when_absent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = "tests.atomicheadchecktest:app_clean"
    assert main(["check", target, "--format", "json"]) == 0
    assert "atomic_get_head" not in json.loads(capsys.readouterr().out)
    assert main(["check", target]) == 0
    assert "Atomic GET actions answering HEAD" not in capsys.readouterr().out
