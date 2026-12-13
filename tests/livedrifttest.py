"""``hinoki check --live``: models against the live database (HNK-DB-003)."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import textwrap
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest

from hinoki import Hinoki, db
from hinoki.__main__ import main
from hinoki.db import Database
from hinoki.errors import FieldError
from hinoki.orm import Model, field, pk, use_database
from hinoki.orm.drift import unused_columns
from hinoki.orm.introspect import (
    Live,
    RawColumn,
    RawIndex,
    RawSchema,
    RawTable,
    build_live,
)
from hinoki.rules import Diagnostic, Models, Project, RuleSet, Severity, Status

APP = """
from uuid import UUID

from hinoki import Hinoki, db
from hinoki.orm import Model, field, pk
from hinoki.rules import Models, RuleSet


@db.table("drift_items")
class Item(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    note: str | None


def create_app() -> Hinoki:
    return Hinoki()


def create_ruled_app() -> Hinoki:
    return Hinoki(rules=RuleSet(Models.match_live_schema()))
"""


@db.table("drift_models")
class Drifting(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    code: str = field(unique=True)
    note: str | None


def _of(diagnostic: Diagnostic, mine: tuple[str, ...]) -> bool:
    return any(
        diagnostic.subject == name or diagnostic.subject.startswith(f"{name}.")
        for name in mine
    )


def drift(models: list[type[Model]], live: Live) -> tuple[list[Diagnostic], list[str]]:
    """What the rule reports for these models, and the unused live columns."""
    rule = Models.match_live_schema(match=__name__)
    mine = tuple(f"{__name__}.{model.__qualname__}" for model in models)
    found = [
        d
        for d in rule.check(Project(Hinoki(), live=live))
        if d.subject == "" or _of(d, mine)
    ]
    return found, unused_columns(models, live)


def live_table(
    *columns: RawColumn,
    indexes: list[RawIndex] | None = None,
    name: str = "drift_models",
) -> RawSchema:
    schema = RawSchema("postgres")
    schema.tables[name] = RawTable(name, list(columns), ("id",), indexes or [])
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
        "drift_models.code has no unique constraint in the database: plan and "
        "apply a migration that creates it (hinoki migrations plan), or remove "
        "the declaration (field(unique=True)) if the database should not have it"
    ]


@db.table("drift_covered")
@db.indexed("code")
@db.indexed("id")
class Covered(Model):
    """Plain indexes on a unique column and on the primary key."""

    id: UUID = pk()
    title: str = field(max_length=40)
    code: str = field(unique=True)
    note: str | None


@db.table("drift_grouped")
@db.indexed("title")
@db.unique("title", "note")
class Grouped(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    code: str
    note: str | None


def test_a_unique_or_primary_key_column_satisfies_a_plain_index() -> None:
    live = build_live(
        live_table(*MATCHING, indexes=MATCHING_INDEXES, name="drift_covered")
    )
    assert drift([Covered], live) == ([], [])


def test_a_missing_index_and_unique_group_name_both_remedies() -> None:
    found, _ = drift([Grouped], build_live(live_table(*MATCHING, name="drift_grouped")))
    assert sorted(d.message for d in found) == [
        "drift_grouped.title index (title) is declared on the model but missing "
        "in the database: plan and apply a migration that creates it (hinoki "
        "migrations plan), or remove the declaration (@db.indexed or "
        "field(index=True)) if the database should not have it",
        "drift_grouped.title, note unique group (title, note) is declared on the "
        "model but missing in the database: plan and apply a migration that "
        "creates it (hinoki migrations plan), or remove the declaration "
        "(@db.unique) if the database should not have it",
    ]


@db.table("drift_multi")
@db.indexed("code", "title")
@db.indexed("note")
class Multi(Model):
    id: UUID = pk()
    title: str = field(max_length=40)
    code: str = field(unique=True)
    note: str | None


def test_a_multi_column_index_names_only_db_indexed() -> None:
    found, _ = drift([Multi], build_live(live_table(*MATCHING, name="drift_multi")))
    by_column = {d.message.split(" index ")[0]: d.message for d in found}
    both = by_column["drift_multi.code, title"]
    assert "(@db.indexed) if the database" in both
    assert "field(index=True)" not in both
    assert "(@db.indexed or field(index=True)) if" in by_column["drift_multi.note"]


def test_a_unique_column_does_not_satisfy_a_longer_index_or_another_column() -> None:
    # `code` is unique, `title` and `note` are not indexed: only the one-column
    # index on `code` would be covered, and there is none in the model.
    found, _ = drift(
        [Multi],
        build_live(
            live_table(
                *MATCHING, indexes=[RawIndex(("code",), True)], name="drift_multi"
            )
        ),
    )
    assert sorted(d.message.split(" index ")[0] for d in found) == [
        "drift_multi.code, title",
        "drift_multi.note",
    ]


def test_a_partial_index_is_noted_on_the_index_messages_only() -> None:
    schema = live_table(*MATCHING, indexes=MATCHING_INDEXES, name="drift_grouped")
    schema.tables["drift_grouped"].notes.append(
        "a partial or expression index was skipped"
    )
    found, _ = drift([Grouped], build_live(schema))
    assert found
    assert all(
        d.message.endswith(
            " (the table has partial or expression indexes that check --live "
            "does not compare)"
        )
        for d in found
    )
    schema.tables["drift_grouped"].columns[1] = RawColumn("title", "integer", True)
    found, _ = drift([Grouped], build_live(schema))
    assert any("title type is" in d.message for d in found)
    assert all("partial" not in d.message for d in found if "type is" in d.message)


def test_extra_live_columns_are_listed_not_diagnosed() -> None:
    extra = (*MATCHING, RawColumn("legacy_flag", "boolean", True))
    found, extras = drift(
        [Drifting], build_live(live_table(*extra, indexes=MATCHING_INDEXES))
    )
    assert found == []
    assert extras == ["drift_models.legacy_flag"]


def make_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str = APP
) -> None:
    (tmp_path / "driftapp.py").write_text(textwrap.dedent(source))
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


APP_METADATA = APP.replace(
    "    note: str | None\n", "    note: str | None\n    metadata: str | None = None\n"
)
WITH_METADATA = (
    "CREATE TABLE drift_items (id uuid PRIMARY KEY, title varchar(40) NOT NULL, "
    "note text, metadata text);"
)


def test_check_live_accepts_a_column_named_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch, APP_METADATA)
    url = sqlite_url(tmp_path, WITH_METADATA)
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    out = capsys.readouterr()
    assert code == 0
    assert "missing" not in out.out + out.err


def test_check_live_notes_a_column_no_model_can_declare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    url = sqlite_url(tmp_path, GOOD.replace("extra text", '"delete" text'))
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    err = capsys.readouterr().err
    assert code == 0
    assert (
        "note: live column drift_items.delete cannot be a model field "
        "(collides with Model.delete); it is left to the database"
    ) in err
    assert "is not used by the models" not in err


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


def test_without_a_live_read_the_rule_is_unverifiable() -> None:
    rule = Models.match_live_schema(match=__name__)
    (found,) = rule.check(Project(Hinoki()))
    assert found.rule_id == "HNK-DB-003"
    assert found.status is Status.UNVERIFIABLE
    assert found.severity is Severity.ERROR
    assert "--live" in found.message
    assert found.subject == ""  # it could not do its job: nothing to waive


def test_the_rule_is_described_like_the_others() -> None:
    described = Models.match_live_schema().describe()
    assert described["id"] == "HNK-DB-003"
    assert described["effects"] == []
    assert described["summary"] == "Models.match_live_schema(match='*')"
    assert "run time" in described["explanation"]


def test_the_rule_never_runs_at_application_startup() -> None:
    app = Hinoki(rules=RuleSet(Models.match_live_schema(match=__name__)))
    app.enforce()  # a startup rule with no database would fail here
    assert Models.match_live_schema().describe()["phase"] == "static"


def test_a_rule_that_matches_no_model_says_so() -> None:
    rule = Models.match_live_schema(match="nowhere.*")
    live = build_live(live_table(*MATCHING, indexes=MATCHING_INDEXES))
    (found,) = rule.check(Project(Hinoki(), live=live))
    assert found.status is Status.UNVERIFIABLE
    assert "names no model" in found.message


def test_the_violations_carry_a_fix_and_a_waivable_subject() -> None:
    found, _ = drift([Drifting], build_live(live_table(*MATCHING)))
    (only,) = found
    assert only.status is Status.VIOLATED
    assert only.fix.startswith("change the model or migrate the database")
    assert only.subject == f"{__name__}.Drifting.code"
    assert ":" in only.location


def test_check_without_live_reports_an_enabled_rule_as_unverifiable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    missing = tmp_path / "does-not-exist.sqlite3"
    monkeypatch.setenv("HINOKI_DATABASE_URL", f"sqlite://{missing}")
    code = main(["check", "driftapp:create_ruled_app", "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    (found,) = report["diagnostics"]
    assert (found["rule"], found["status"]) == ("HNK-DB-003", "unverifiable")
    assert report["rules"] == 1
    assert not missing.exists()


def test_check_live_uses_the_enabled_rule_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    url = sqlite_url(tmp_path, BAD)
    args = ["check", "driftapp:create_ruled_app", "--live", "--database", url]
    code = main([*args, "--format", "json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["rules"] == 1
    assert {d["rule"] for d in report["diagnostics"]} == {"HNK-DB-003"}
    assert {d["status"] for d in report["diagnostics"]} == {"violated"}


def test_a_waiver_in_hinoki_rules_toml_accepts_a_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(tmp_path, monkeypatch)
    waivers = tmp_path / "hinoki-rules.toml"
    waivers.write_text(
        textwrap.dedent(
            """
            [[waiver]]
            rule = "HNK-DB-003"
            target = "driftapp.Item.note"
            reason = "the column arrives with the next release"
            owner = "data-team"
            """
        )
    )
    url = sqlite_url(tmp_path, BAD)
    code = main(
        [
            "check",
            "driftapp:create_app",
            "--live",
            "--database",
            url,
            "--waivers",
            str(waivers),
            "--format",
            "json",
        ]
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    (found,) = report["diagnostics"]
    assert found["status"] == "waived"
    assert "data-team" in found["waiver"]


def test_a_waiver_still_matches_an_index_finding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    make_project(
        tmp_path,
        monkeypatch,
        APP.replace(
            '@db.table("drift_items")', '@db.table("drift_items")\n@db.indexed("title")'
        ),
    )
    waivers = tmp_path / "hinoki-rules.toml"
    waivers.write_text(
        textwrap.dedent(
            """
            [[waiver]]
            rule = "HNK-DB-003"
            target = "driftapp.Item.title"
            reason = "the index is created by the next migration"
            owner = "data-team"
            """
        )
    )
    url = sqlite_url(
        tmp_path,
        GOOD + "CREATE INDEX drift_open ON drift_items (title) WHERE note IS NULL;",
    )
    args = ["check", "driftapp:create_app", "--live", "--database", url]
    assert main([*args, "--waivers", str(waivers), "--format", "json"]) == 0
    (found,) = json.loads(capsys.readouterr().out)["diagnostics"]
    assert found["status"] == "waived"
    assert "declared on the model but missing" in found["message"]
    assert found["message"].endswith("does not compare)")


POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")


@pytest.mark.skipif(POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set")
def test_check_live_reports_a_drift_on_postgresql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert POSTGRES_URL is not None

    async def run(statements: list[str]) -> None:
        database = await Database.connect(POSTGRES_URL)
        try:
            for statement in statements:
                await database.aexecute(statement)
        finally:
            database.close()

    make_project(tmp_path, monkeypatch)
    asyncio.run(run(["DROP TABLE IF EXISTS drift_items", BAD]))
    try:
        code = main(
            [
                "check",
                "driftapp:create_ruled_app",
                "--live",
                "--database",
                POSTGRES_URL,
                "--format",
                "json",
            ]
        )
        report = json.loads(capsys.readouterr().out)
        assert code == 1
        assert [d["message"] for d in report["diagnostics"]] == [
            "drift_items.note is missing in the database"
        ]
        asyncio.run(run(["DROP TABLE drift_items", GOOD]))
        assert (
            main(
                [
                    "check",
                    "driftapp:create_ruled_app",
                    "--live",
                    "--database",
                    POSTGRES_URL,
                ]
            )
            == 0
        )
    finally:
        asyncio.run(run(["DROP TABLE IF EXISTS drift_items"]))


APP_STAMPED = APP.replace(
    "from uuid import UUID\n",
    "from datetime import datetime\nfrom uuid import UUID\n",
    1,
).replace(
    "    note: str | None\n", "    note: str | None\n    stamped_at: datetime\n", 1
)


def stamped_table(declared: str) -> str:
    return (
        "CREATE TABLE drift_items (id uuid PRIMARY KEY, title varchar(40) NOT NULL, "
        f"note text, stamped_at {declared} NOT NULL DEFAULT CURRENT_TIMESTAMP);"
    )


@pytest.mark.parametrize("declared", ["text", "timestamp", "datetime"])
def test_a_datetime_field_matches_a_text_column_on_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declared: str,
) -> None:
    make_project(tmp_path, monkeypatch, APP_STAMPED)
    url = sqlite_url(tmp_path, stamped_table(declared))
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    out = capsys.readouterr()
    assert code == 0, out.out
    assert "stamped_at" not in out.out


@pytest.mark.parametrize("declared", ["varchar(32)", "integer", "blob"])
def test_a_datetime_field_over_another_sqlite_type_is_still_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declared: str,
) -> None:
    make_project(tmp_path, monkeypatch, APP_STAMPED)
    url = sqlite_url(tmp_path, stamped_table(declared))
    code = main(["check", "driftapp:create_app", "--live", "--database", url])
    assert code == 1
    assert "drift_items.stamped_at type is" in capsys.readouterr().out


def test_a_datetime_field_over_a_text_column_is_drift_on_postgres() -> None:
    class Stamped(Model, table="drift_stamped"):
        id: int = field(primary_key=True)
        stamped_at: datetime

    schema = RawSchema("postgres")
    schema.tables["drift_stamped"] = RawTable(
        "drift_stamped",
        [RawColumn("id", "integer", False), RawColumn("stamped_at", "text", False)],
        ("id",),
        [],
    )
    found, _ = drift([Stamped], build_live(schema))
    assert [d.message for d in found] == [
        "drift_stamped.stamped_at type is text, models say timestamptz"
    ]


class LegacyPrice(Model, table="legacy_decimal_prices"):
    id: int = pk()
    amount: Decimal


@pytest.mark.parametrize("declared_type", ["text", "varchar(80)", "decimal(20, 2)"])
def test_sqlite_decimal_drift_checks_text_affinity(declared_type: str) -> None:
    raw = live_table(
        RawColumn("id", "integer", False),
        RawColumn("amount", declared_type, False),
        name=LegacyPrice.__table__,
    )
    raw.dialect = "sqlite"
    found, _ = drift([LegacyPrice], build_live(raw))
    if declared_type.startswith("decimal"):
        assert [d.subject for d in found] == [f"{__name__}.LegacyPrice.amount"]
        assert "TEXT affinity" in found[0].message
    else:
        assert found == []


async def test_sqlite_decimal_reads_integer_without_rounding(tmp_path: Path) -> None:
    database = await Database.connect(f"sqlite:///{tmp_path / 'amounts.sqlite3'}")
    try:
        await database.aexecute(
            "CREATE TABLE legacy_decimal_prices "
            "(id INTEGER PRIMARY KEY, amount DECIMAL NOT NULL)"
        )
        await database.aexecute(
            "INSERT INTO legacy_decimal_prices VALUES (1, 9007199254740993), (2, 0.1)"
        )
        with use_database(database):
            assert (await LegacyPrice.filter(id=1).aget()).amount == Decimal(
                "9007199254740993"
            )
            with pytest.raises(FieldError, match=r"LegacyPrice\.amount"):
                await LegacyPrice.filter(id=2).aget()
    finally:
        database.close()
