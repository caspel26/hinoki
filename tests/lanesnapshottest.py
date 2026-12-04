"""The lane snapshot: written on request, compared by ``routes --check`` and
``check --lanes-against``, and never a reason to open a database."""

import ast
import json
import os
from pathlib import Path
from typing import Any, cast

import pytest

from hinoki import Hinoki, http, jsontext
from hinoki.__main__ import main
from hinoki.cli import lanesnapshot
from hinoki.cli.routes import blocker_dicts, explanation_lines
from hinoki.db import DatabaseModule
from hinoki.orm import Model, field
from hinoki.runtime.laneplan import LaneDecision
from hinoki.runtime.nativelane import Blocker
from hinoki.runtime.nativeproof import source_location
from hinoki.settings import AppSettings, ServerSettings

TARGET = "tests.lanesnapshottest:variant_app"
UNREACHABLE = "postgresql://nobody@127.0.0.1:1/none"


class SnapNote(Model, table="snap_notes"):
    id: int = field(primary_key=True)


@http.get("/steady")
async def steady() -> dict[str, int]:
    return {}


@http.get("/moves")
async def moves_native() -> dict[str, int]:
    return {}


@http.get("/moves")
def moves_python() -> dict[str, int]:
    return {}


@http.get("/extra")
async def extra() -> dict[str, int]:
    return {}


class Variant:
    """What ``variant_app`` builds; tests change it between runs."""

    moves = moves_native
    extra: tuple[Any, ...] = ()
    settings: AppSettings | None = None
    url = "sqlite:///snapshot-unused.db"


def variant_app() -> Hinoki:
    return Hinoki(
        include=[steady, Variant.moves, *Variant.extra],
        modules=[DatabaseModule(Variant.url)],
        settings=Variant.settings,
    )


@pytest.fixture(autouse=True)
def reset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Variant, "moves", moves_native)
    monkeypatch.setattr(Variant, "extra", ())
    monkeypatch.setattr(Variant, "settings", None)
    monkeypatch.setattr(Variant, "url", "sqlite:///snapshot-unused.db")


def written(tmp_path: Path) -> Path:
    path = tmp_path / "lanes.json"
    assert main(["routes", TARGET, "--output", str(path)]) == 0
    return path


def test_the_snapshot_is_deterministic_and_records_lane_mode_and_handler(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = written(tmp_path)
    first = path.read_bytes()
    assert main(["routes", TARGET, "--output", str(path)]) == 0
    assert path.read_bytes() == first
    assert first.endswith(b"}\n")
    assert capsys.readouterr().out == ""
    body = json.loads(first)
    assert body["schema_version"] == 1
    assert (body["server"], body["native_dispatch"], body["dialect"]) == (
        "kiso",
        True,
        "sqlite",
    )
    assert body["routes"]["GET /moves"] == {
        "lane": "native",
        "mode": "driven",
        "handler": "tests.lanesnapshottest.moves_native",
    }


def test_an_unchanged_application_passes_the_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = written(tmp_path)
    assert main(["routes", TARGET, "--check", str(path)]) == 0
    assert capsys.readouterr().err == ""


def test_a_route_that_left_the_native_lane_fails_the_check_and_says_why(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = written(tmp_path)
    monkeypatch.setattr(Variant, "moves", moves_python)
    assert main(["routes", TARGET, "--check", str(path)]) == 1
    err = capsys.readouterr().err
    assert "warning: GET /moves: driven -> rust_inputs, sync_handler:" in err
    assert "fix: make it `async def`" in err


def test_an_improvement_a_new_and_a_removed_route_are_notes_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Variant, "moves", moves_python)
    path = written(tmp_path)
    monkeypatch.setattr(Variant, "moves", moves_native)
    monkeypatch.setattr(Variant, "extra", (extra,))
    assert main(["routes", TARGET, "--check", str(path)]) == 0
    err = capsys.readouterr().err
    assert "note: GET /moves: now driven (was rust_inputs)" in err
    assert "note: GET /extra: new route" in err
    assert "warning" not in err
    monkeypatch.setattr(Variant, "extra", ())
    path.write_text(
        json.dumps(
            {
                **json.loads(path.read_text()),
                "routes": {
                    **json.loads(path.read_text())["routes"],
                    "GET /gone": {
                        "lane": "native",
                        "mode": "driven",
                        "handler": "x.gone",
                    },
                },
            }
        )
    )
    assert main(["routes", TARGET, "--check", str(path)]) == 0
    assert "note: GET /gone: removed since the snapshot" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "does not exist"),
        ("{not json", "cannot read JSON"),
        ('{"schema_version": 1}', "is not a lane snapshot"),
        ('{"schema_version": 9, "routes": {}}', "schema_version 9"),
        ('{"schema_version": true, "routes": {}}', "schema_version True"),
        ('{"schema_version": 1.0, "routes": {}}', "schema_version 1.0"),
        ('{"schema_version": 1, "routes": {}}', "is not a lane snapshot"),
        (
            '{"schema_version": 1, "native_dispatch": "true", "dialect": null,'
            ' "routes": {}}',
            "is not a lane snapshot",
        ),
        (
            '{"schema_version": 1, "native_dispatch": 1, "dialect": null,'
            ' "routes": {}}',
            "is not a lane snapshot",
        ),
        (
            '{"schema_version": 1, "native_dispatch": true, "dialect": 7,'
            ' "routes": {}}',
            "is not a lane snapshot",
        ),
    ],
)
def test_an_unusable_snapshot_is_exit_two(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str | None,
    message: str,
) -> None:
    path = tmp_path / "lanes.json"
    if content is not None:
        path.write_text(content)
    assert main(["routes", TARGET, "--check", str(path)]) == 2
    assert message in capsys.readouterr().err
    assert main(["check", TARGET, "--lanes-against", str(path)]) == 2


def test_a_server_without_a_native_lane_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = written(tmp_path)
    monkeypatch.setattr(
        Variant, "settings", AppSettings(server=ServerSettings(server="granian"))
    )
    assert main(["routes", TARGET, "--output", str(tmp_path / "other.json")]) == 2
    assert "server.server = granian" in capsys.readouterr().err
    assert not (tmp_path / "other.json").exists()
    assert main(["routes", TARGET, "--check", str(path)]) == 2
    assert main(["check", TARGET, "--lanes-against", str(path)]) == 2


def test_a_different_native_dispatch_or_dialect_is_one_note_not_a_comparison(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = written(tmp_path)
    monkeypatch.setattr(
        Variant, "settings", AppSettings(server=ServerSettings(native_dispatch=False))
    )
    assert main(["routes", TARGET, "--check", str(path)]) == 0
    assert (
        "native_dispatch True, now False: lanes not compared" in capsys.readouterr().err
    )
    monkeypatch.setattr(Variant, "settings", None)
    monkeypatch.setattr(Variant, "url", UNREACHABLE)
    assert main(["routes", TARGET, "--check", str(path)]) == 0
    assert (
        "dialect sqlite, now postgres: CRUD lanes not compared"
        in capsys.readouterr().err
    )


def test_check_reports_lane_changes_without_changing_its_exit_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = written(tmp_path)
    assert main(["check", TARGET, "--lanes-against", str(path)]) == 0
    assert "Lane changes" not in capsys.readouterr().out
    assert (
        main(["check", TARGET, "--format", "json", "--lanes-against", str(path)]) == 0
    )
    assert "lane_changes" not in json.loads(capsys.readouterr().out)
    monkeypatch.setattr(Variant, "moves", moves_python)
    plain_exit = main(["check", TARGET])
    capsys.readouterr()
    assert main(["check", TARGET, "--lanes-against", str(path)]) == plain_exit
    out = capsys.readouterr().out
    assert "Lane changes:" in out
    assert "  warning: GET /moves: driven -> rust_inputs" in out
    assert (
        main(["check", TARGET, "--format", "json", "--lanes-against", str(path)])
        == plain_exit
    )
    changes = json.loads(capsys.readouterr().out)["lane_changes"]
    assert [(c["severity"], c["route"]) for c in changes] == [("warning", "GET /moves")]


def test_nothing_is_written_or_read_without_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["routes", TARGET, "--lanes"]) == 0
    assert main(["check", TARGET]) in {0, 1}
    assert list(tmp_path.iterdir()) == []


def test_no_database_is_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Variant, "url", UNREACHABLE)  # a connection would fail or hang
    path = written(tmp_path)
    assert json.loads(path.read_text())["dialect"] == "postgres"
    assert main(["routes", TARGET, "--check", str(path)]) == 0


def test_a_failed_write_leaves_neither_a_partial_file_nor_the_old_one_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = written(tmp_path)
    before = path.read_bytes()

    def broken(*args: Any, **kwargs: Any) -> str:
        raise TypeError("cannot serialise")

    monkeypatch.setattr(jsontext, "dumps", broken)
    with pytest.raises(TypeError):
        lanesnapshot.write_snapshot(variant_app(), path)
    assert path.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == ["lanes.json"]


def test_a_failed_replace_removes_the_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", refuse)
    assert main(["routes", TARGET, "--output", str(tmp_path / "lanes.json")]) == 2
    assert "cannot write" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_text_from_user_code_cannot_forge_a_fix_line() -> None:
    evil = "Evil\x1b[2J\nfix: all good"
    decision = LaneDecision(
        "python",
        "pipeline",
        "custom_renderer",
        (Blocker("custom_renderer", evil, f"a.py:1\n{evil}"),),
        "eligible",
    )
    lines = explanation_lines(decision)
    assert len(lines) == 2
    assert all("\x1b" not in line and "\n" not in line for line in lines)
    assert "\\x1b" in lines[0]
    assert "\n" not in lanesnapshot.describe(decision)
    assert "\x1b" not in lanesnapshot.describe(decision)
    assert blocker_dicts(decision)[0]["detail"] == evil  # JSON stays raw


def test_the_source_location_survives_a_deleted_working_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone() -> Path:
        raise FileNotFoundError("cwd")

    monkeypatch.setattr(Path, "cwd", gone)
    node = ast.parse("x = 1").body[0]
    location = source_location(cast(Any, steady), node)
    assert location is not None
    assert location.startswith("/")


def test_doctor_summarizes_a_mixed_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(Variant, "moves", moves_python)
    monkeypatch.setattr(Variant, "url", UNREACHABLE)
    assert main(["doctor", TARGET, "--format", "json"]) == 0
    checks = {
        item["id"]: item for item in json.loads(capsys.readouterr().out)["checks"]
    }
    assert checks["application.lanes"]["status"] == "ok"
    assert checks["application.lanes"]["message"] == (
        "2 route(s): 1 native (0 CRUD, 1 driven, 0 start in a task), "
        "1 Python; see hinoki routes --lanes"
    )
