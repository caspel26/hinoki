"""``hinoki check --live``: models against the live database (HNK-DB-003)."""

from __future__ import annotations

import json
import sqlite3
import sys
import textwrap
from pathlib import Path
from uuid import UUID

import pytest

from hinoki import db
from hinoki.__main__ import main
from hinoki.cli.livedrift import drift
from hinoki.orm import Model, field, pk
from hinoki.orm.introspect import (
    RawColumn,
    RawIndex,
    RawSchema,
    RawTable,
    build_live,
)

APP = """
from uuid import UUID

from hinoki import Hinoki, db
from hinoki.orm import Model, field, pk


@db.table("drift_items")
class Item(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    note: str | None


def create_app() -> Hinoki:
    return Hinoki()
"""


@db.table("drift_models")
class Drifting(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    code: str = field(unique=True)
    note: str | None


def live_table(*columns: RawColumn, indexes: list[RawIndex] | None = None) -> RawSchema:
    schema = RawSchema("postgres")
    schema.tables["drift_models"] = RawTable(
        "drift_models", list(columns), ("id",), indexes or []
    )
    return schema


MATCHING = (
    RawColumn("id", "uuid", False),
    RawColumn("title", "character varying", False, 40),
    RawColumn("code", "text", False),
    RawColumn("note", "text", True),
)
MATCHING_INDEXES = [RawIndex(("code",), True)]


def test_a_matching_schema_has_no_drift() -> None:
    live = build_live(live_table(*MATCHING, indexes=MATCHING_INDEXES))
    assert drift([Drifting], live) == ([], [])


def test_missing_table_column_type_and_nullability_are_violations() -> None:
    assert [
        d.message for d in drift([Drifting], build_live(RawSchema("postgres")))[0]
    ] == ["table 'drift_models' is missing in the database"]
    columns = (
        MATCHING[0],
        RawColumn("title", "integer", True),
        MATCHING[2],
    )
    found, _ = drift(
        [Drifting], build_live(live_table(*columns, indexes=MATCHING_INDEXES))
    )
    messages = sorted(d.message for d in found)
    assert messages == [
        "drift_models.note is missing in the database",
        "drift_models.title is nullable in the database",
        "drift_models.title type is bigint, models say varchar(40)",
    ]
    assert {d.rule_id for d in found} == {"HNK-DB-003"}
    assert all(d.subject.startswith(f"{__name__}.Drifting.") for d in found)


def test_a_missing_unique_constraint_is_a_violation() -> None:
    found, _ = drift([Drifting], build_live(live_table(*MATCHING)))
    assert [d.message for d in found] == [
        "drift_models.code has no unique constraint in the database"
    ]


def test_extra_live_columns_are_listed_not_diagnosed() -> None:
    extra = (*MATCHING, RawColumn("legacy_flag", "boolean", True))
    found, extras = drift(
        [Drifting], build_live(live_table(*extra, indexes=MATCHING_INDEXES))
    )
    assert found == []
    assert extras == ["drift_models.legacy_flag"]


def make_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "driftapp.py").write_text(textwrap.dedent(APP))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for name in [m for m in sys.modules if m == "driftapp"]:
        del sys.modules[name]


def sqlite_url(tmp_path: Path, ddl: str) -> str:
    path = tmp_path / "drift.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(ddl)
    connection.commit()
    connection.close()
    return f"sqlite://{path}"


GOOD = (
    "CREATE TABLE drift_items (id uuid PRIMARY KEY, title varchar(40) NOT NULL, "
    "note text, extra text);"
)
BAD = "CREATE TABLE drift_items (id uuid PRIMARY KEY, title varchar(40) NOT NULL);"


def test_check_live_reports_drift_and_exits_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    url = sqlite_url(tmp_path, BAD)
    code = main(
        [
            "check",
            "driftapp:create_app",
            "--live",
            "--database",
            url,
            "--format",
            "json",
        ]
    )
    out = capsys.readouterr()
    assert code == 1
    report = json.loads(out.out)
    assert [d["rule"] for d in report["diagnostics"]] == ["HNK-DB-003"]
    assert "drift_items.note is missing in the database" in out.out


def test_check_live_lists_extras_and_exits_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    url = sqlite_url(tmp_path, GOOD)
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    out = capsys.readouterr()
    assert code == 0
    assert "drift_items.extra" in out.err


def test_check_without_live_never_opens_the_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    missing = tmp_path / "does-not-exist.sqlite3"
    monkeypatch.setenv("HINOKI_DATABASE_URL", f"sqlite://{missing}")
    code = main(["check", "driftapp:create_app"])
    assert code == 0
    assert not missing.exists()
    assert "HNK-DB-003" not in capsys.readouterr().out


def test_check_live_with_an_unreachable_database_is_a_usage_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    url = f"sqlite://{tmp_path}/nothing.sqlite3"
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    assert code == 2
    assert "not found" in capsys.readouterr().err
    assert not (tmp_path / "nothing.sqlite3").exists()
