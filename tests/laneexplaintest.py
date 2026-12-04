"""The lane decision: why a route is on the Python lane, with a fix for each."""

import json
import re
from pathlib import Path
from typing import Annotated, Any

import pytest

from hinoki import Field, Hinoki, http
from hinoki.__main__ import main
from hinoki.db import DatabaseModule
from hinoki.http.request import Request
from hinoki.orm import Model, field
from hinoki.runtime import nativelane, nativeproof, servercore
from hinoki.runtime.laneplan import LANE_HINTS, decide_lanes, explain
from hinoki.runtime.nativelane import lane_blockers, lane_refusal, task_refusal
from hinoki.runtime.nativeproof import ProofError, proof_findings, prove
from hinoki.runtime.pipeline import Pipeline
from tests.nativelanetest import sync_auth, timed_any


class LaneNote(Model, table="lane_notes"):
    id: int = field(primary_key=True)
    title: str = ""


@http.get("/ok/{note_id}")
async def ok(note_id: int) -> dict[str, int]:
    row = await LaneNote.aget(id=note_id)
    return {"id": row.id}


@http.get("/locked/{note_id}")
async def locked(note_id: int) -> dict[str, int]:
    row = await LaneNote.filter(id=note_id).for_update().afirst()
    assert row is not None
    return {"id": row.id}


@http.get("/plain")
def plain() -> dict[str, str]:
    return {}


@http.get("/request")
async def with_request(request: Request) -> dict[str, str]:
    return {}


@http.get("/bounded")
async def bounded(limit: Annotated[int, Field(le=100)] = 10) -> dict[str, int]:
    return {"limit": limit}


@http.get("/old", deprecated=True)
async def old() -> dict[str, int]:
    return {}


class Remote:
    @staticmethod
    async def fetch() -> int:
        return 1


@http.get("/foreign")
async def foreign() -> dict[str, int]:
    first = await Remote.fetch()
    second = await Remote.fetch()
    return {"n": first + second}


APP_HANDLERS: list[Any] = [ok, locked, plain, with_request, bounded, old, foreign]


def pipeline_of(*handlers: Any) -> Pipeline:
    return Pipeline(Hinoki(include=list(handlers)))


def decisions(*handlers: Any, native_dispatch: bool = True) -> dict[str, Any]:
    pipeline = pipeline_of(*handlers)
    found = decide_lanes(pipeline, native_dispatch=native_dispatch)
    return {
        binding.route.path: decision
        for binding, decision in zip(pipeline.bindings, found, strict=True)
    }


def test_a_driven_handler_has_no_blocker() -> None:
    found = decisions(*APP_HANDLERS)["/ok/{note_id}"]
    assert (found.lane, found.mode, found.reason) == (
        "native",
        "driven",
        "native_dispatch",
    )
    assert found.blockers == ()


@pytest.mark.parametrize(
    ("path", "code", "fix"),
    [
        ("/locked/{note_id}", "proof_queryset_step", "Python lane only"),
        ("/plain", "sync_handler", "async def"),
        ("/request", "takes_request", "drop `Request`"),
        ("/bounded", "constrained_query_parameter", "drop `Field(...)`"),
        ("/old", "deprecated", None),
        ("/foreign", "proof_await_not_model", "keep the Python lane"),
    ],
)
def test_each_reason_names_its_code_and_a_fix(
    path: str, code: str, fix: str | None
) -> None:
    found = decisions(*APP_HANDLERS)[path]
    assert (found.lane, found.reason) == ("python", code)
    text, hint = explain(found.blockers[0])
    assert text
    if fix is None:
        assert hint is None
    else:
        assert hint is not None
        assert fix in hint


def test_a_proof_finding_says_where_it_was_found() -> None:
    first = decisions(*APP_HANDLERS)["/locked/{note_id}"].blockers[0]
    line = (
        Path(__file__)
        .read_text()
        .splitlines()
        .index("    row = await LaneNote.filter(id=note_id).for_update().afirst()")
    )
    assert first.location is not None
    assert first.location.endswith(f"laneexplaintest.py:{line + 1}")
    assert not first.location.startswith("/")  # relative to the working directory


def test_findings_are_deduplicated_bounded_and_start_with_the_proof_error() -> None:
    for handler in (locked, foreign, plain):
        raw = handler.__wrapped__ if hasattr(handler, "__wrapped__") else handler
        with pytest.raises(ProofError) as raised:
            prove(raw)
        findings = proof_findings(raw)
        assert findings[0].code == raised.value.code
        assert findings[0].message == str(raised.value)
    # two awaits fail at two lines, so they are two findings
    assert len(proof_findings(foreign)) == 2
    assert len({(f.code, f.location) for f in proof_findings(foreign)}) == 2
    assert len(proof_findings(foreign, limit=1)) == 1


def test_findings_never_exceed_the_limit() -> None:
    body = "\n".join(f"    v{n} = await Remote.fetch()" for n in range(9))
    namespace: dict[str, Any] = {"Remote": Remote}
    exec(f"async def many():\n{body}\n    return 1", namespace)  # noqa: S102
    assert len(proof_findings(namespace["many"])) <= 5


def test_the_decision_agrees_with_what_the_server_selects() -> None:
    pipeline = pipeline_of(*APP_HANDLERS)
    for binding in pipeline.bindings:
        blockers = lane_blockers(binding, pipeline.events)
        assert (not blockers) == (lane_refusal(binding, pipeline.events) is None)
        assert servercore.native_handler_eligible(binding) == (
            not servercore.native_handler_blockers(binding)
        )


def test_native_dispatch_off_drives_no_handler() -> None:
    found = decisions(ok, plain, native_dispatch=False)
    assert found["/ok/{note_id}"].lane == "python"
    assert found["/ok/{note_id}"].mode == "rust_inputs"
    assert found["/ok/{note_id}"].reason == "native_dispatch_off"
    assert found["/plain"].mode == "rust_inputs"
    assert [b.code for b in found["/plain"].blockers] == [
        "native_dispatch_off",
        "sync_handler",
    ]


def test_a_guard_that_needs_a_task_is_native_but_starts_in_one() -> None:
    found = decisions(timed_any, sync_auth)
    assert (found["/timed-any"].lane, found["/timed-any"].mode) == (
        "native",
        "driven_in_task",
    )
    assert found["/timed-any"].blockers[0].code == "guard_needs_task"
    assert found["/sync-auth"].mode == "driven"
    assert found["/sync-auth"].blockers == ()


def test_only_routes_that_read_the_request_have_a_task_to_judge() -> None:
    pipeline = pipeline_of(ok, timed_any)
    reasons = {
        binding.route.path: task_refusal(binding, pipeline.events)
        for binding in pipeline.bindings
    }
    assert reasons["/ok/{note_id}"] is None
    assert reasons["/timed-any"] is not None


def test_a_generated_crud_route_is_a_crud_plan() -> None:
    from tests.crudplantest import plan_items_app  # noqa: PLC0415

    found = decide_lanes(Pipeline(plan_items_app()))
    assert "crud" in {d.mode for d in found}
    assert all(d.crud_reason == "eligible" for d in found if d.mode == "crud")


def test_every_code_the_lane_can_give_has_words() -> None:
    gates = re.findall(r'append\(\("([a-z_]+)"', Path(servercore.__file__).read_text())
    proofs = re.findall(r'"(proof_[a-z_]+)"', Path(nativeproof.__file__).read_text())
    codes = re.findall(r'"([a-z_]+_handler)"', Path(nativelane.__file__).read_text())
    emitted = {*gates, *proofs, *codes, "sync_handler", "unsupported_input"}
    assert emitted <= LANE_HINTS.keys()
    assert all(text for text, _fix in LANE_HINTS.values())


def test_routes_json_carries_the_mode_and_blockers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["routes", "tests.laneexplaintest:app", "--format", "json"]) == 0
    items = {i["path"]: i for i in json.loads(capsys.readouterr().out)}
    locked_row = items["/locked/{note_id}"]
    assert locked_row["lane"] == "python"
    assert locked_row["lane_reason"] == "proof_queryset_step"
    assert locked_row["lane_mode"] == "rust_inputs"
    blocker = locked_row["lane_blockers"][0]
    assert blocker["code"] == "proof_queryset_step"
    assert blocker["location"].endswith(
        "laneexplaintest.py:" + blocker["location"].split(":")[-1]
    )
    assert blocker["text"] and blocker["fix"]
    assert items["/ok/{note_id}"]["lane_blockers"] == []
    assert items["/ok/{note_id}"]["lane_mode"] == "driven"


def test_routes_text_shows_why_and_fix_only_for_a_route_that_is_not_native(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["routes", "tests.laneexplaintest:app", "--lanes"]) == 0
    out = capsys.readouterr().out.splitlines()
    ok_at = next(i for i, line in enumerate(out) if "/ok/{note_id}" in line)
    assert "[native: native_dispatch]" in out[ok_at]
    assert not out[ok_at + 1].startswith("    why:")
    plain_at = next(i for i, line in enumerate(out) if "/plain" in line)
    assert "[python: sync_handler]" in out[plain_at]
    assert out[plain_at + 1].startswith("    why: a plain `def`")
    assert out[plain_at + 2].startswith("    fix: make it `async def`")


app = Hinoki(include=APP_HANDLERS, modules=[DatabaseModule("sqlite:///lane-unused.db")])
