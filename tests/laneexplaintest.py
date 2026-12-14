"""The lane decision: why a route is on the Python lane, with a fix for each."""

import functools
import importlib
import inspect
import json
import re
from pathlib import Path
from typing import Annotated, Any

import pytest

from hinoki import Field, Hinoki, Schema, crud, http
from hinoki.__main__ import main
from hinoki.db import DatabaseModule
from hinoki.http.request import Request
from hinoki.orm import Model, field
from hinoki.runtime import crudplan, nativelane, nativeproof, servercore
from hinoki.runtime.kiso import KisoWorker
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


async def observe_impl(handler: Any, **kwargs: object) -> dict[str, object]:
    del handler
    return dict(kwargs)


def observed(handler: Any) -> Any:
    """An async partial that keeps the route signature, as the Kiso tests use."""
    wrapper: Any = functools.partial(observe_impl, handler)
    wrapper.__signature__ = inspect.signature(handler)
    wrapper.__annotations__ = handler.__annotations__
    wrapper.__wrapped__ = handler
    wrapper.__name__ = handler.__name__
    wrapper.__qualname__ = handler.__qualname__
    return wrapper


@http.get("/partial", validate_response=False)
@observed
async def partial_route(view: str = "a") -> object:
    raise AssertionError("replaced by the wrapper")


APP_HANDLERS: list[Any] = [
    ok,
    locked,
    plain,
    with_request,
    bounded,
    old,
    foreign,
    partial_route,
]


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
        ("/partial", "proof_not_plain_async", "use a plain `async def`"),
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


async def many_foreign() -> int:
    return (
        await Remote.fetch()
        + await Remote.fetch()
        + await Remote.fetch()
        + await Remote.fetch()
        + await Remote.fetch()
        + await Remote.fetch()
        + await Remote.fetch()
    )


def test_findings_never_exceed_the_limit() -> None:
    assert len(proof_findings(many_foreign, limit=50)) == 7
    assert len(proof_findings(many_foreign)) == 5


def partial_app() -> Hinoki:
    return Hinoki(include=[partial_route, ok])


def crud_app() -> Hinoki:
    from tests.crudplantest import plan_items_app  # noqa: PLC0415

    return plan_items_app()


def project_app(name: str) -> Any:
    def build() -> Hinoki:
        module = importlib.import_module(f"tests.projects.{name}")
        return module.create_app()  # type: ignore[no-any-return]

    return build


def mixed_app() -> Hinoki:
    return Hinoki(
        include=[*APP_HANDLERS, timed_any, sync_auth],
        modules=[DatabaseModule("sqlite:///lane-unused.db")],
    )


def server_lanes(app: Hinoki, native_dispatch: bool) -> list[tuple[str, str]]:
    """The (lane, mode) of each route as ``KisoWorker`` selects it at startup,
    without a socket: the constructor classifies and picks the CRUD plans,
    ``_select_lane`` picks the driven routes, ``in_task`` the ones in a task."""
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native_dispatch)
    lane = worker._select_lane()
    driven = lane.actions if lane is not None else frozenset()
    in_task = lane.in_task if lane is not None else frozenset()
    selections = worker.pipeline.crud_plan_selections
    found = []
    for action, binding in enumerate(worker.pipeline.bindings):
        if selections[action] is not None:
            found.append(("native", "crud"))
        elif action in in_task:
            found.append(("native", "driven_in_task"))
        elif action in driven:
            found.append(("native", "driven"))
        else:
            eligible = servercore.native_handler_eligible(binding)
            found.append(("python", "rust_inputs" if eligible else "pipeline"))
    return found


@pytest.mark.parametrize("native_dispatch", [True, False])
@pytest.mark.parametrize(
    "build",
    [
        mixed_app,
        partial_app,
        crud_app,
        project_app("probeapp"),
        project_app("publicapp"),
        project_app("rulesapp"),
        project_app("profileapp"),
    ],
)
async def test_the_decision_agrees_with_what_the_server_selects(
    build: Any, native_dispatch: bool
) -> None:
    app = build()
    decided = decide_lanes(Pipeline(app), native_dispatch=native_dispatch)
    selected = server_lanes(build(), native_dispatch)
    assert [(d.lane, d.mode) for d in decided] == selected
    assert decided


def test_the_blockers_agree_with_the_refusal_of_the_server() -> None:
    pipeline = pipeline_of(*APP_HANDLERS)
    for binding in pipeline.bindings:
        blockers = lane_blockers(binding, pipeline.events)
        assert (not blockers) == (lane_refusal(binding, pipeline.events) is None)
        assert servercore.native_handler_eligible(binding) == (
            not servercore.native_handler_blockers(binding)
        )


def test_the_words_of_a_proof_error_are_stable() -> None:
    async def plain_async() -> None:
        return None

    @functools.wraps(plain_async)
    async def wrapped() -> None:
        return None

    words = {}
    for name, func in {
        "partial": partial_route,
        "sync": plain.__wrapped__ if hasattr(plain, "__wrapped__") else plain,
        "wrapped": wrapped,
    }.items():
        with pytest.raises(ProofError) as raised:
            prove(func)
        words[name] = (raised.value.code, str(raised.value))
    assert words == {
        "partial": ("proof_not_plain_async", "not a plain async function"),
        "sync": ("proof_not_plain_async", "not a plain async function"),
        "wrapped": ("proof_wrapped", "wrapped by another decorator"),
    }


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
    plans = re.findall(
        r'^ {8,12}(?:\(.*, )?"([a-z][a-z_]+)"(?:\),?|,)$',
        Path(crudplan.__file__).read_text(),
        re.MULTILINE,
    )
    formatter = re.findall(
        r'return "(error_formatter|response_options)"',
        Path(crudplan.__file__).read_text(),
    )
    assert set(formatter) == {"response_options", "error_formatter"}
    emitted = {*gates, *proofs, *codes, *plans, *formatter}
    emitted |= {"sync_handler", "unsupported_input"}
    emitted.discard(
        "not_generated_crud_action"
    )  # never the reason of a generated route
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


def test_a_partial_handler_does_not_crash_the_lane_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = "tests.laneexplaintest:partial_app"
    assert main(["routes", target, "--lanes"]) == 0
    assert "proof_not_plain_async" in capsys.readouterr().out
    assert main(["routes", target, "--format", "json"]) == 0
    items = {i["path"]: i for i in json.loads(capsys.readouterr().out)}
    assert items["/partial"]["lane_reason"] == "proof_not_plain_async"
    snapshot = tmp_path / "lanes.json"
    assert main(["routes", target, "--output", str(snapshot)]) == 0
    assert main(["check", target, "--lanes-against", str(snapshot)]) in {0, 1}
    assert "Traceback" not in capsys.readouterr().err


def test_crud_routes_lanes_omits_internal_resources_self_frame(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class LaneNote(Model, table="le_crud_notes"):
        id: int = field(primary_key=True)
        title: str

        def before_save(self) -> None:
            pass

    class LaneNoteOut(Schema):
        id: int
        title: str

    crud_app = Hinoki(
        include=[crud(LaneNote, path="/lane-notes", read=LaneNoteOut)],
        modules=[DatabaseModule("sqlite:///lane-crud-unused.db")],
    )
    monkeypatch.setattr("hinoki.cli.routes.build_app", lambda _target: crud_app)
    assert main(["routes", "app:app", "--lanes"]) == 0
    out = capsys.readouterr().out
    assert "self is a local name" not in out
    assert "resources.py" not in out
