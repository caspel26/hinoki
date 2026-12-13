"""``hinoki migrations adopt``: record a live schema as the baseline migration.

SQLite always; PostgreSQL when ``HINOKI_TEST_DATABASE_URL`` names a disposable
database (the tests create and drop ``adopt_*`` tables in ``public``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from hinoki.__main__ import main
from hinoki.db import Database
from hinoki.orm.migrations import migration_files, state_of, statements

POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")
BACKENDS = [
    "sqlite",
    pytest.param(
        "postgres",
        marks=pytest.mark.skipif(
            POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set"
        ),
    ),
]
TABLES = ("adopt_tags", "adopt_notes")
DDL = [
    "CREATE TABLE adopt_notes (id uuid PRIMARY KEY, "
    "title varchar(40) NOT NULL, body text, legacy_flag boolean)",
    "CREATE UNIQUE INDEX adopt_notes_title ON adopt_notes (title)",
    "CREATE TABLE adopt_tags (id uuid PRIMARY KEY, "
    "note_id uuid NOT NULL REFERENCES adopt_notes (id), "
    "label varchar(20) NOT NULL)",
    "CREATE INDEX adopt_tags_note ON adopt_tags (note_id)",
]
COUNTER = 0


def drops(url: str) -> list[str]:
    cascade = "" if url.startswith("sqlite://") else " CASCADE"
    return [f"DROP TABLE IF EXISTS {name}{cascade}" for name in TABLES]


def run_sql(url: str, statements_: list[str]) -> None:
    """Run statements on the database the CLI will read, from outside it."""
    if url.startswith("sqlite://"):
        connection = sqlite3.connect(url.removeprefix("sqlite://"))
        for statement in statements_:
            connection.execute(statement)
        connection.commit()
        connection.close()
        return

    async def go() -> None:
        database = await Database.connect(url)
        try:
            for statement in statements_:
                await database.aexecute(statement)
        finally:
            database.close()

    asyncio.run(go())


def tables_of(url: str) -> set[str]:
    if url.startswith("sqlite://"):
        connection = sqlite3.connect(url.removeprefix("sqlite://"))
        rows = connection.execute("SELECT name FROM sqlite_master").fetchall()
        connection.close()
        return {row[0] for row in rows}

    async def go() -> set[str]:
        database = await Database.connect(url)
        try:
            rows = await database.afetch(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
        finally:
            database.close()
        return {row["table_name"] for row in rows}

    return asyncio.run(go())


def count_rows(url: str, table: str) -> int:
    if url.startswith("sqlite://"):
        connection = sqlite3.connect(url.removeprefix("sqlite://"))
        query = f"SELECT count(*) FROM {table}"  # noqa: S608 - a test table name
        found = connection.execute(query).fetchone()[0]
        connection.close()
        return int(found)

    async def go() -> int:
        database = await Database.connect(url)
        try:
            query = f"SELECT count(*) AS n FROM {table}"  # noqa: S608 - a test table
            rows = await database.afetch(query)
        finally:
            database.close()
        return int(rows[0]["n"])

    return asyncio.run(go())


@dataclass
class Adoptable:
    root: Path
    package: str
    url: str

    @property
    def migrations(self) -> Path:
        return self.root / self.package / "migrations"

    def adopt(self, *extra: str) -> int:
        return main(["migrations", "adopt", self.package, *extra])


def write_package(root: Path, package: str, models: str) -> None:
    (root / package / "migrations").mkdir(parents=True)
    (root / package / "__init__.py").write_text("")
    (root / package / "migrations" / "__init__.py").write_text("")
    (root / package / "models.py").write_text(models)
    (root / "hinoki.toml").write_text(
        f'[project]\napplication = "{package}.main:app"\n\n'
        f'[[apps]]\nname = "{package}"\nmodels = "{package}.models"\n'
        f'migrations = "{package}.migrations"\nrequires = []\n'
    )


@pytest.fixture(params=BACKENDS)
def adoptable(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Adoptable]:
    """A project whose models were generated from a live database, as the
    documented workflow does it."""
    global COUNTER  # noqa: PLW0603 - a package name no earlier test imported
    COUNTER += 1
    package = f"adoptapp{COUNTER}"
    if request.param == "sqlite":
        url = f"sqlite://{tmp_path / 'legacy.sqlite3'}"
        run_sql(url, ["CREATE TABLE IF NOT EXISTS keep_alive (x integer)"])
    else:
        assert POSTGRES_URL is not None
        url = POSTGRES_URL
        run_sql(url, drops(url))
    run_sql(url, DDL)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("HINOKI_DATABASE_URL", url)
    assert (
        main(["db", "introspect", "--database", url, "--tables", ",".join(TABLES)]) == 0
    )
    models = capsys.readouterr().out
    write_package(tmp_path, package, models)
    try:
        yield Adoptable(tmp_path, package, url)
    finally:
        run_sql(url, drops(url))
        for name in [m for m in sys.modules if m.startswith(package)]:
            del sys.modules[name]


def snapshot(url: str) -> object:
    """Everything an adoption must not change: the SQLite file's bytes, or the
    PostgreSQL table names and row counts."""
    if url.startswith("sqlite://"):
        return hashlib.sha256(Path(url.removeprefix("sqlite://")).read_bytes()).digest()
    return (sorted(tables_of(url)), [count_rows(url, name) for name in TABLES])


def test_adopt_writes_an_empty_baseline_and_plan_stops_proposing_tables(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["migrations", "plan", adoptable.package, "--check"]) == 1  # create
    capsys.readouterr()
    before = snapshot(adoptable.url)
    tables_before = tables_of(adoptable.url)
    assert adoptable.adopt() == 0
    out = capsys.readouterr().out
    assert "0001-adopted" in out and "adopt_notes" in out
    (baseline,) = migration_files(adoptable.migrations)
    text = baseline.read_text()
    assert "adopted = true" in text
    assert statements(text) == []
    stored = json.loads(baseline.with_suffix(".state.json").read_text())
    models = sys.modules[f"{adoptable.package}.models"]
    expected = state_of([models.AdoptNote, models.AdoptTag])
    assert stored["tables"] == expected["tables"]
    assert main(["migrations", "plan", adoptable.package, "--check"]) == 0
    assert snapshot(adoptable.url) == before  # tables, rows and the file untouched
    # A shared PostgreSQL may hold a ledger from other tests: adoption adds none.
    assert tables_of(adoptable.url) == tables_before


def test_applying_the_baseline_records_it_and_changes_no_table(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    run_sql(
        adoptable.url,
        [
            "INSERT INTO adopt_notes (id, title) VALUES "
            "('00000000-0000-0000-0000-000000000001', 'kept')"
        ],
    )
    assert adoptable.adopt() == 0
    assert main(["migrations", "apply", adoptable.package]) == 0
    capsys.readouterr()
    assert main(["migrations", "status", adoptable.package]) == 0
    assert "applied" in capsys.readouterr().out
    assert count_rows(adoptable.url, "adopt_notes") == 1
    assert {"adopt_notes", "adopt_tags", "hinoki_migrations"} <= tables_of(
        adoptable.url
    )


def test_dry_run_prints_the_baseline_and_writes_nothing(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    before = snapshot(adoptable.url)
    assert adoptable.adopt("--dry-run") == 0
    out = capsys.readouterr().out
    assert "would write" in out and "0001-adopted" in out
    assert "adopt_notes" in out and "adopt_tags" in out
    assert migration_files(adoptable.migrations) == []
    assert snapshot(adoptable.url) == before


def test_a_name_replaces_the_default_slug(adoptable: Adoptable) -> None:
    assert adoptable.adopt("--name", "legacy-baseline") == 0
    (baseline,) = migration_files(adoptable.migrations)
    assert baseline.name == "0001-legacy-baseline.sql"


def test_an_app_that_already_has_migrations_is_refused(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["migrations", "plan", adoptable.package, "--name", "first"]) == 0
    capsys.readouterr()
    written = sorted(path.name for path in adoptable.migrations.iterdir())
    assert adoptable.adopt() == 1
    assert "already has migrations" in capsys.readouterr().err
    assert sorted(path.name for path in adoptable.migrations.iterdir()) == written


def test_a_database_that_lacks_what_the_models_need_is_refused(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    models = adoptable.root / adoptable.package / "models.py"
    models.write_text(
        models.read_text().replace(
            "    label: str", "    colour: str | None\n    label: str", 1
        )
    )
    assert "colour" in models.read_text()
    assert adoptable.adopt() == 1
    err = capsys.readouterr().err
    assert "adopt_tags.colour is missing in the database" in err
    assert "hinoki check --live" in err
    assert migration_files(adoptable.migrations) == []


def test_adopt_refuses_a_missing_index_with_the_adopt_steps(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    models = adoptable.root / adoptable.package / "models.py"
    text = models.read_text().replace(
        "class AdoptTag(", '@db.indexed("label")\nclass AdoptTag(', 1
    )
    assert "@db.indexed" in text
    models.write_text(text)
    assert adoptable.adopt() == 1
    err = capsys.readouterr().err
    assert "adopt_tags.label index (label) is declared on the model" in err
    assert "remove the declaration (@db.indexed or field(index=True))" in err
    assert "restore it and run hinoki migrations plan and apply" in err
    assert "creates it" not in err
    assert migration_files(adoptable.migrations) == []


def test_extra_live_columns_do_not_block_an_adoption(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    models = adoptable.root / adoptable.package / "models.py"
    lines = [
        line for line in models.read_text().splitlines() if "legacy_flag" not in line
    ]
    models.write_text("\n".join(lines) + "\n")
    assert adoptable.adopt() == 0
    assert "adopt_notes.legacy_flag" in capsys.readouterr().err


def test_a_missing_sqlite_file_is_not_created(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_package(
        tmp_path,
        "adoptabsent",
        "from hinoki.orm import Model, field\n\n\n"
        "class Note(Model, table='adopt_absent'):\n"
        "    id: int = field(primary_key=True, default=0)\n",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    absent = tmp_path / "absent.sqlite3"
    code = main(
        ["migrations", "adopt", "adoptabsent", "--database", f"sqlite://{absent}"]
    )
    assert code == 1
    assert "not found" in capsys.readouterr().err
    assert not absent.exists()
    assert migration_files(tmp_path / "adoptabsent" / "migrations") == []


@pytest.mark.parametrize("scheme", ["mysql", "mariadb"])
def test_mysql_and_mariadb_are_refused_before_any_connection(
    scheme: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_package(
        tmp_path,
        f"adopt{scheme}",
        "from hinoki.orm import Model, field\n\n\n"
        "class Note(Model, table='adopt_refused'):\n"
        "    id: int = field(primary_key=True, default=0)\n",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    url = f"{scheme}://nobody@127.0.0.1:1/none"
    assert main(["migrations", "adopt", f"adopt{scheme}", "--database", url]) == 1
    assert "PostgreSQL and SQLite" in capsys.readouterr().err
    assert migration_files(tmp_path / f"adopt{scheme}" / "migrations") == []


def test_an_unknown_app_is_an_error(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["migrations", "adopt", "missing"]) == 1
    assert "missing" in capsys.readouterr().err


def test_a_column_named_metadata_does_not_block_an_adoption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_package(
        tmp_path,
        "adoptmetadata",
        "from hinoki.orm import Model, field\n\n\n"
        "class Note(Model, table='adopt_metadata'):\n"
        "    id: int = field(primary_key=True, default=0)\n"
        "    metadata: str | None = None\n",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    url = f"sqlite://{tmp_path / 'legacy.sqlite3'}"
    run_sql(
        url,
        [
            "CREATE TABLE adopt_metadata (id integer PRIMARY KEY, metadata text, "
            '"returning" text)',
            "CREATE TABLE keep_alive (x integer)",
        ],
    )
    assert main(["migrations", "adopt", "adoptmetadata", "--database", url]) == 0
    err = capsys.readouterr().err
    assert "missing" not in err
    assert (
        "note: live column adopt_metadata.returning cannot be a model field "
        "(reserved for acreate/aupdate options); it is left to the database"
    ) in err
    assert len(migration_files(tmp_path / "adoptmetadata" / "migrations")) == 1


STAMPED_MODELS = """
from datetime import datetime

from hinoki.orm import Model, field


class AdoptEvent(Model, table="adopt_events"):
    id: int = field(primary_key=True)
    created_at: datetime
"""


@pytest.mark.parametrize(
    ("declared", "code"), [("text", 0), ("varchar(32)", 1)], ids=["text", "varchar"]
)
def test_adopt_takes_a_text_column_for_a_datetime_field_on_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    declared: str,
    code: int,
) -> None:
    global COUNTER  # noqa: PLW0603 - a package name no earlier test imported
    COUNTER += 1
    package = f"adoptapp{COUNTER}"
    url = f"sqlite://{tmp_path / 'legacy.sqlite3'}"
    run_sql(
        url,
        [
            "CREATE TABLE adopt_events (id integer PRIMARY KEY, "
            f"created_at {declared} NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        ],
    )
    write_package(tmp_path, package, STAMPED_MODELS)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("HINOKI_DATABASE_URL", url)
    try:
        assert main(["migrations", "adopt", package]) == code
        err = capsys.readouterr().err
        if code == 0:
            (baseline,) = migration_files(tmp_path / package / "migrations")
            stored = json.loads(baseline.with_suffix(".state.json").read_text())
            columns = stored["tables"]["adopt_events"]["columns"]
            assert columns["created_at"]["type"] == "timestamptz"
        else:
            assert "adopt_events.created_at type is varchar(32)" in err
    finally:
        for name in [m for m in sys.modules if m.startswith(package)]:
            del sys.modules[name]


@pytest.mark.parametrize("expires", ["2099-01-01", "2000-01-01"])
def test_adopt_applies_live_drift_waivers(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str], expires: str
) -> None:
    run_sql(adoptable.url, ["DROP INDEX adopt_tags_note"])
    waiver = adoptable.root / "hinoki-rules.toml"
    waiver.write_text(
        f'[[waiver]]\nrule = "HNK-DB-003"\n'
        f'target = "{adoptable.package}.models.AdoptTag.note_id"\n'
        f'reason = "Managed by the legacy service"\nowner = "platform"\n'
        f"expires = {expires}\n"
    )
    if expires == "2000-01-01":
        assert adoptable.adopt() == 1
        assert "index (note_id)" in capsys.readouterr().err
        assert migration_files(adoptable.migrations) == []
    else:
        assert adoptable.adopt() == 0
        assert "Managed by the legacy service" in capsys.readouterr().err
        assert main(["migrations", "plan", adoptable.package, "--check"]) == 0


def test_adopt_accepts_legacy_sqlite_json_text(
    adoptable: Adoptable, capsys: pytest.CaptureFixture[str]
) -> None:
    if not adoptable.url.startswith("sqlite://"):
        pytest.skip("SQLite stores JsonValue as text")
    models = adoptable.root / adoptable.package / "models.py"
    source = models.read_text()
    assert "    body: str | None" in source
    models.write_text(
        "from hinoki.schema import JsonValue\n"
        + source.replace("    body: str | None", "    body: JsonValue | None")
    )
    assert adoptable.adopt() == 0, capsys.readouterr().err
    assert main(["migrations", "plan", adoptable.package, "--check"]) == 0
