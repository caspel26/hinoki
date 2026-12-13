"""``hinoki db introspect``: live schema to state to model source."""

from __future__ import annotations

import ast
import copy
import importlib.util
import os
import sqlite3
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from hinoki.__main__ import main
from hinoki.cli.db import introspect
from hinoki.db import Database
from hinoki.errors import MigrationError
from hinoki.orm import Model, use_database
from hinoki.orm.drift import default_findings, differences, unused_columns
from hinoki.orm.introspect import (
    SQLITE_NO_XINFO_NOTE,
    RawColumn,
    RawForeignKey,
    RawIndex,
    RawSchema,
    RawTable,
    ReadOnlySqlite,
    _pg_column,
    _pg_fill,
    build_live,
    pg_columns_query,
    read_schema,
)
from hinoki.orm.migrations import state_of
from hinoki.orm.modelsource import app_default, render_models

SQLITE_DDL = """
CREATE TABLE orgs (
    id char(36) PRIMARY KEY,
    name varchar(50) NOT NULL UNIQUE,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE members (
    id integer PRIMARY KEY,
    org_id char(36) NOT NULL REFERENCES orgs (id)
        DEFERRABLE INITIALLY DEFERRED,
    boss_id integer REFERENCES members (id) ON DELETE SET NULL,
    email varchar(50),
    note text NOT NULL,
    score real,
    active boolean NOT NULL,
    meta json,
    blob_data blob,
    born date,
    UNIQUE (org_id, email)
);
CREATE INDEX members_email ON members (email);
CREATE INDEX members_org_note ON members (org_id, note);
CREATE TABLE team_links (
    member_id integer NOT NULL REFERENCES members (id) ON DELETE CASCADE,
    team_id integer NOT NULL,
    PRIMARY KEY (member_id, team_id)
);
CREATE TABLE no_key (value text);
CREATE VIEW member_names AS SELECT note FROM members;
"""
# SQLite has no UUID type; "uuid" is accepted as a declared type name.
SQLITE_DDL = SQLITE_DDL.replace("char(36)", "uuid")
LOAD = 0


def make_database(tmp_path: Path, ddl: str = SQLITE_DDL) -> str:
    path = tmp_path / "live.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(ddl)
    connection.commit()
    connection.close()
    return f"sqlite://{path}"


def load_source(source: str, tmp_path: Path) -> ModuleType:
    global LOAD  # noqa: PLW0603 - unique module names across tests
    LOAD += 1
    name = f"generated_models_{LOAD}"
    path = tmp_path / f"{name}.py"
    path.write_text(source)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def generated_models(module: ModuleType) -> list[type[Model]]:
    return [
        value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, Model)
        and value is not Model
        and value.__module__ == module.__name__
    ]


async def test_sqlite_round_trip_matches_the_live_state(tmp_path: Path) -> None:
    url = make_database(tmp_path)
    live = await introspect(url, None, "public")
    source = render_models(live, "test")
    models = generated_models(load_source(source, tmp_path))
    assert {m.__table__ for m in models} == {"orgs", "members"}
    assert state_of(models) == live.state
    table = live.state["tables"]["members"]
    assert table["columns"]["org_id"]["references"] == {
        "table": "orgs",
        "column": "id",
        "on_delete": "no_action",
    }
    assert table["columns"]["boss_id"]["references"] is None
    assert table["columns"]["email"] == {
        "type": "varchar(50)",
        "nullable": True,
        "primary_key": False,
        "unique": False,
        "references": None,
    }
    assert table["unique"] == [["org_id", "email"]]
    assert table["indexes"] == [["email"], ["org_id", "note"]]
    assert live.defaults == {"orgs": {"created_at": "CURRENT_TIMESTAMP"}}


async def test_the_source_reports_what_it_could_not_model(tmp_path: Path) -> None:
    live = await introspect(make_database(tmp_path), None, "public")
    source = render_models(live)
    assert "# db default: CURRENT_TIMESTAMP" in source
    assert "# TODO: born (date) cannot be a field; omitted" in source
    assert "# skipped: member_names: view" in source
    assert "# skipped: no_key: no primary key" in source
    assert "# skipped: team_links: composite primary key" in source
    assert "boss_id" in source
    assert "boss_id -> members skipped (a model cannot reference itself)" in source


async def test_output_is_deterministic_and_read_only(tmp_path: Path) -> None:
    url = make_database(tmp_path)
    path = Path(url.removeprefix("sqlite://"))
    before = path.read_bytes()
    first = render_models(await introspect(url, None, "public"))
    second = render_models(await introspect(url, None, "public"))
    assert first == second
    assert path.read_bytes() == before
    connection = sqlite3.connect(path)
    names = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
    connection.close()
    assert "hinoki_migrations" not in names


async def test_a_missing_sqlite_file_is_not_created(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path}/absent.sqlite3"
    with pytest.raises(MigrationError, match="not found"):
        await introspect(url, None, "public")
    assert not (tmp_path / "absent.sqlite3").exists()


async def test_sqlite_partial_and_expression_indexes_are_noted(
    tmp_path: Path,
) -> None:
    path = tmp_path / "partial.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE docs (id integer PRIMARY KEY, code text NOT NULL, "
        "state text NOT NULL);"
        "CREATE INDEX docs_open ON docs (code) WHERE state = 'open';"
        "CREATE INDEX docs_lower ON docs (lower(code));"
        "CREATE INDEX docs_state ON docs (state);"
    )
    connection.commit()
    connection.close()
    live = await introspect(f"sqlite://{path}", None, "public")
    assert live.notes["docs"] == ("a partial or expression index was skipped",)
    assert live.state["tables"]["docs"]["indexes"] == [["state"]]


async def test_tables_filter_and_unknown_table(tmp_path: Path) -> None:
    url = make_database(tmp_path)
    live = await introspect(url, {"orgs"}, "public")
    assert list(live.state["tables"]) == ["orgs"]
    with pytest.raises(MigrationError, match="no such table: nope"):
        await introspect(url, {"nope"}, "public")


def test_the_command_prints_models_and_writes_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = make_database(tmp_path)
    assert main(["db", "introspect", "--database", url]) == 0
    out = capsys.readouterr()
    assert '@db.table("orgs")' in out.out
    assert "skipped no_key: no primary key" in out.err
    target = tmp_path / "models.py"
    assert main(["db", "introspect", "--database", url, "--output", str(target)]) == 0
    assert target.read_text() == out.out
    assert main(["db", "introspect", "--database", f"sqlite://{tmp_path}/no.db"]) == 2


@pytest.mark.parametrize("name", ["missing/models.py", "."])
def test_an_unwritable_output_path_is_an_error_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    url = make_database(tmp_path)
    target = tmp_path / name
    argv = ["db", "introspect", "--database", url, "--output", str(target)]
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert f"error: cannot write {target}: " in captured.err
    assert "wrote" not in captured.err
    assert not (tmp_path / "missing").exists()


def fake_schema() -> RawSchema:
    schema = RawSchema("postgres")
    schema.tables["accounts"] = RawTable(
        "accounts",
        [
            RawColumn("id", "uuid", False),
            RawColumn("code", "character varying", False, 12),
            RawColumn("balance", "numeric", False, None, "0"),
            RawColumn("shape", "point", True),
            RawColumn("class", "text", True),
        ],
        ("id",),
        [RawIndex(("code",), True), RawIndex(("balance",), False)],
    )
    schema.tables["entries"] = RawTable(
        "entries",
        [
            RawColumn("id", "bigint", False),
            RawColumn("account_id", "uuid", True),
            RawColumn("other_id", "uuid", True),
            RawColumn("at", "timestamp with time zone", False),
        ],
        ("id",),
        [],
        [
            RawForeignKey(("account_id",), "accounts", ("id",), "set_null"),
            RawForeignKey(("other_id",), "accounts", ("id",), "set_default"),
        ],
    )
    return schema


def test_build_live_from_a_fake_introspection_result() -> None:
    live = build_live(fake_schema())
    accounts = live.state["tables"]["accounts"]
    assert accounts["columns"]["code"]["type"] == "varchar(12)"
    assert accounts["columns"]["code"]["unique"] is True
    assert accounts["indexes"] == [["balance"]]
    assert "shape" not in accounts["columns"]
    assert live.unsupported["accounts"]["shape"] == "point"
    # A keyword stays in the state: only the source cannot declare it.
    assert accounts["columns"]["class"]["type"] == "text"
    assert live.names == {"accounts": {"class": "a Python keyword"}}
    assert live.defaults == {"accounts": {"balance": "0"}}
    entries = live.state["tables"]["entries"]
    assert entries["columns"]["account_id"]["references"]["on_delete"] == "set_null"
    assert entries["columns"]["other_id"]["references"] is None
    assert "unsupported rule ON DELETE set_default" in "".join(live.notes["entries"])


def test_fake_result_renders_importable_models(tmp_path: Path) -> None:
    live = build_live(fake_schema())
    source = render_models(live)
    # "class" is a keyword: omitted with a note, never emitted as a field.
    assert "# TODO: class (a Python keyword) cannot be a field; omitted" in source
    assert "account_id: UUID | None = foreign_key(" in source
    assert "Account, on_delete=OnDelete.SET_NULL)" in source
    assert source.index("class Account(") < source.index("class Entry(")
    models = generated_models(load_source(source, tmp_path))
    state = copy.deepcopy(live.state)
    del state["tables"]["accounts"]["columns"]["class"]
    assert state_of(models) == state


def test_unreferenced_or_cyclic_tables_still_render(tmp_path: Path) -> None:
    schema = RawSchema("postgres")
    for name, other in (("a_items", "b_items"), ("b_items", "a_items")):
        schema.tables[name] = RawTable(
            name,
            [RawColumn("id", "bigint", False), RawColumn("peer_id", "bigint", True)],
            ("id",),
            [],
            [RawForeignKey(("peer_id",), other, ("id",), "no_action")],
        )
    live = build_live(schema)
    source = render_models(live)
    assert "# TODO: references" in source
    load_source(source, tmp_path)


def test_hostile_database_metadata_cannot_inject_code(tmp_path: Path) -> None:
    schema = RawSchema("postgres")
    evil_table = 'users"")\nimport os; os.system("id")\n#'
    schema.tables[evil_table] = RawTable(
        evil_table,
        [
            RawColumn("id", "bigint", False, default="1\nimport os; os.system('id')"),
            RawColumn("bad\ncol", "geometry", True),
        ],
        ("id",),
        [],
        [],
    )
    schema.skipped.append("v\nimport os; os.system('id')")
    live = build_live(schema)
    source = render_models(live, source='db"""\nimport os')
    ast.parse(source)
    assert "\nimport os" not in source


def test_non_bmp_and_control_characters_in_names_survive_or_vanish() -> None:
    schema = RawSchema("sqlite")
    name = "caf\u00e9_\U0001f600"
    schema.tables[name] = RawTable(
        name, [RawColumn("id", "bigint", False)], ("id",), [], []
    )
    schema.skipped.append("v\x00iew\u202etxt: bidi\u2066")
    source = render_models(build_live(schema))
    tree = ast.parse(source)
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert name in literals
    assert "\x00" not in source
    assert "\u202e" not in source
    assert "\u2066" not in source


def test_table_with_only_unusable_columns_renders_pass() -> None:
    schema = RawSchema("sqlite")
    schema.tables["reserved_only"] = RawTable(
        "reserved_only",
        [RawColumn("class", "text", False)],
        ("class",),
        [],
        [],
    )
    live = build_live(schema)
    source = render_models(live)
    ast.parse(source)
    assert "    pass" in source


def test_groups_and_keys_on_an_unusable_column_are_dropped_with_a_note(
    tmp_path: Path,
) -> None:
    schema = RawSchema("postgres")
    schema.tables["owners"] = RawTable(
        "owners", [RawColumn("id", "uuid", False)], ("id",)
    )
    schema.tables["legacy"] = RawTable(
        "legacy",
        [
            RawColumn("id", "uuid", False),
            RawColumn("returning", "text", False),
            RawColumn("class", "uuid", True),
            RawColumn("code", "text", False),
            RawColumn("point", "point", True),
        ],
        ("id",),
        [
            RawIndex(("returning", "code"), False),
            RawIndex(("class", "code"), True),
            RawIndex(("code",), False),
        ],
        [RawForeignKey(("class",), "owners", ("id",), "cascade")],
    )
    live = build_live(schema)
    assert live.names == {
        "legacy": {
            "returning": "reserved for acreate/aupdate options",
            "class": "a Python keyword",
        }
    }
    source = render_models(live)
    assert "# TODO: returning (reserved for acreate/aupdate options)" in source
    assert "(so is its foreign key to owners)" in source
    assert "# TODO: indexed on returning, code skipped" in source
    assert "# TODO: unique on class, code skipped" in source
    assert '@db.indexed("code")' in source
    assert "returning:" not in source.replace("# TODO: returning", "")
    loaded = {m.__name__: m for m in generated_models(load_source(source, tmp_path))}
    legacy = loaded["Legacy"]
    assert sorted(legacy.__columns__) == ["code", "id"]  # the import is the proof


POSTGRES_URL = os.environ.get("HINOKI_TEST_DATABASE_URL")


@pytest.fixture
async def postgres() -> AsyncIterator[str]:
    assert POSTGRES_URL is not None
    database = await Database.connect(POSTGRES_URL)
    ddl = [
        "DROP SCHEMA IF EXISTS introspect_t CASCADE",
        "CREATE SCHEMA introspect_t",
        "CREATE TABLE introspect_t.orgs (id uuid PRIMARY KEY, "
        "name varchar(50) NOT NULL UNIQUE, "
        "created_at timestamptz NOT NULL DEFAULT now())",
        "CREATE TABLE introspect_t.members (id bigint PRIMARY KEY, "
        "org_id uuid NOT NULL REFERENCES introspect_t.orgs (id) "
        "DEFERRABLE INITIALLY DEFERRED, "
        "boss_id bigint REFERENCES introspect_t.members (id) ON DELETE SET NULL, "
        "email varchar(50), note text NOT NULL, amount numeric(10, 2), "
        "meta jsonb, UNIQUE (org_id, email))",
        "CREATE INDEX members_org_note ON introspect_t.members (org_id, note)",
        "CREATE INDEX members_lower_email ON introspect_t.members (lower(email))",
        "CREATE VIEW introspect_t.v AS SELECT id FROM introspect_t.members",
    ]
    try:
        for statement in ddl:
            await database.aexecute(statement)
        yield POSTGRES_URL
    finally:
        await database.aexecute("DROP SCHEMA IF EXISTS introspect_t CASCADE")
        database.close()


@pytest.mark.skipif(POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set")
async def test_postgres_round_trip(postgres: str, tmp_path: Path) -> None:
    live = await introspect(postgres, None, "introspect_t")
    members = live.state["tables"]["members"]
    assert members["columns"]["org_id"]["references"]["on_delete"] == "no_action"
    assert members["columns"]["boss_id"]["references"] is None  # self-reference
    assert members["unique"] == [["org_id", "email"]]
    assert members["indexes"] == [["org_id", "note"]]
    assert "expression index" in "".join(live.notes["members"])
    assert live.defaults == {"orgs": {"created_at": "now()"}}
    assert "v: view" in live.skipped
    models = generated_models(load_source(render_models(live), tmp_path))
    assert state_of(models) == live.state


def test_a_foreign_key_to_an_omitted_primary_key_says_the_class_cannot_import() -> None:
    schema = RawSchema("postgres")
    schema.tables["owners"] = RawTable(
        "owners", [RawColumn("class", "uuid", False)], ("class",)
    )
    schema.tables["pets"] = RawTable(
        "pets",
        [RawColumn("id", "uuid", False), RawColumn("owner", "uuid", False)],
        ("id",),
        [],
        [RawForeignKey(("owner",), "owners", ("class",), "cascade")],
    )
    source = render_models(build_live(schema))
    assert "the class cannot be imported until a primary key is added" in source
    assert "owners.class cannot be a field, so this class cannot be imported" in source
    ast.parse(source)


def test_postgres_notes_one_partial_index_note_per_table() -> None:
    raw = RawSchema("postgres")
    raw.tables["t"] = RawTable("t", [], (), [])
    special = {"table_name": "t", "special": True}
    _pg_fill(raw, [], [], [special, special])
    assert raw.tables["t"].notes == ["a partial or expression index was skipped"]


class FallbackSqlite(ReadOnlySqlite):
    """A SQLite before 3.26: ``pragma_table_xinfo`` does not exist."""

    async def afetch(self, sql: str, *params: Any) -> list[Any]:
        if "pragma_table_xinfo" in sql:
            raise sqlite3.OperationalError("no such table: pragma_table_xinfo")
        return await super().afetch(sql, *params)


async def test_sqlite_without_table_xinfo_reads_no_generated_columns(
    tmp_path: Path,
) -> None:
    path = tmp_path / "old.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE t (id uuid PRIMARY KEY, a integer, "
        "b integer GENERATED ALWAYS AS (a * 2) VIRTUAL);"
    )
    connection.close()
    for reader_class, noted in ((ReadOnlySqlite, False), (FallbackSqlite, True)):
        reader = reader_class(str(path))
        try:
            raw = await read_schema(reader)
        finally:
            reader.close()
        table = raw.tables["t"]
        assert [c.name for c in table.columns] == (
            ["id", "a"] if noted else ["id", "a", "b"]
        )  # table_info omits the generated column
        assert (SQLITE_NO_XINFO_NOTE in table.notes) is noted
        assert build_live(raw).generated == ({} if noted else {"t": {"b": "generated"}})


def test_the_postgres_columns_query_asks_only_for_what_the_server_has() -> None:
    assert "is_identity" not in pg_columns_query(90600)
    assert "is_generated" not in pg_columns_query(90600)
    assert "is_identity" in pg_columns_query(110000)
    assert "is_generated" not in pg_columns_query(110000)
    assert "is_identity" in pg_columns_query(120000)
    assert "is_generated" in pg_columns_query(120000)


def test_postgres_identity_and_generated_rows_become_a_generated_kind() -> None:
    base = {
        "column_name": "c",
        "data_type": "bigint",
        "is_nullable": "NO",
        "length": None,
        "column_default": None,
    }
    assert _pg_column(base).generated is None  # an old server: no extra columns
    always = {**base, "is_identity": "YES", "identity_generation": "ALWAYS"}
    assert _pg_column(always).generated == "identity always"
    by_default = {**base, "is_identity": "YES", "identity_generation": "BY DEFAULT"}
    assert _pg_column(by_default).generated == "identity by default"
    stored = {**base, "is_identity": "NO", "is_generated": "ALWAYS"}
    assert _pg_column(stored).generated == "generated"
    plain = {**base, "is_identity": "NO", "is_generated": "NEVER"}
    assert _pg_column(plain).generated is None


@pytest.mark.skipif(POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set")
async def test_postgres_reads_identity_and_generated_columns() -> None:
    assert POSTGRES_URL is not None
    database = await Database.connect(POSTGRES_URL)
    try:
        await database.aexecute("DROP SCHEMA IF EXISTS introspect_g CASCADE")
        await database.aexecute("CREATE SCHEMA introspect_g")
        await database.aexecute(
            "CREATE TABLE introspect_g.t (id bigint GENERATED ALWAYS AS IDENTITY "
            "PRIMARY KEY, n bigint GENERATED BY DEFAULT AS IDENTITY, "
            "created_at timestamptz NOT NULL DEFAULT now(), a integer, "
            "b integer GENERATED ALWAYS AS (a * 2) STORED, "
            "s bigserial)"
        )
        live = await introspect(POSTGRES_URL, None, "introspect_g")
    finally:
        await database.aexecute("DROP SCHEMA IF EXISTS introspect_g CASCADE")
        database.close()
    assert live.generated == {
        "t": {"id": "identity always", "n": "identity by default", "b": "generated"}
    }
    assert live.defaults["t"]["created_at"] == "now()"
    assert live.defaults["t"]["s"].startswith("nextval(")


async def test_generated_columns_are_omitted_from_the_model_source(
    tmp_path: Path,
) -> None:
    path = tmp_path / "gen.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        "CREATE TABLE t (id uuid PRIMARY KEY, a integer, "
        "b integer GENERATED ALWAYS AS (a * 2) STORED, "
        "c integer GENERATED ALWAYS AS (a + 1) VIRTUAL);"
        "CREATE UNIQUE INDEX t_b ON t (b);"
        "CREATE INDEX t_ac ON t (a, c);"
        "CREATE INDEX t_a ON t (a);"
    )
    connection.close()
    reader = ReadOnlySqlite(str(path))
    try:
        live = build_live(await read_schema(reader))
    finally:
        reader.close()
    source = render_models(live)
    assert (
        "    # TODO: b is generated by the database and cannot be written; omitted"
        in source
    )
    assert (
        "    # TODO: c is generated by the database and cannot be written; omitted"
        in source
    )
    assert "    b:" not in source and "    c:" not in source
    assert '@db.indexed("a")' in source
    assert "indexed on a, c skipped" in source
    loaded = generated_models(load_source(source, tmp_path))
    assert sorted(loaded[0].__columns__) == ["a", "id"]  # the import is the proof


@pytest.mark.parametrize(
    ("state_type", "expression", "expected"),
    [
        ("timestamptz", "now()", ("default_factory=utc_now", "utc_now")),
        ("timestamptz", "CURRENT_TIMESTAMP", ("default_factory=utc_now", "utc_now")),
        (
            "timestamptz",
            "timezone('utc'::text, now())",
            ("default_factory=utc_now", "utc_now"),
        ),
        ("uuid", "gen_random_uuid()", ("default_factory=uuid4", "uuid4")),
        ("uuid", "UUID_GENERATE_V4( )", ("default_factory=uuid4", "uuid4")),
        ("boolean", "true", ("default=True", None)),
        ("boolean", "FALSE", ("default=False", None)),
        ("boolean", "1", ("default=True", None)),
        ("bigint", "42", ("default=42", None)),
        ("bigint", "'-7'::integer", ("default=-7", None)),
        ("text", "'x'::text", ('default="x"', None)),
        ("varchar(9)", "'it''s'::character varying", ('default="it\'s"', None)),
        ("text", "'plain'", ('default="plain"', None)),
        # Pairs that must stay comments.
        ("jsonb", "'{}'::jsonb", None),
        ("jsonb", "'{}'", None),
        ("text", "CURRENT_TIMESTAMP", None),
        ("text", "now()", None),
        ("bigint", "0.5", None),
        ("bigint", "1 + 1", None),
        ("bigint", "nextval('s'::regclass)", None),
        ("boolean", "2", None),
        ("boolean", "'true'", None),
        ("uuid", "'00000000-0000-0000-0000-000000000000'::uuid", None),
        ("timestamptz", "now() + interval '1 day'", None),
        ("timestamptz", "(now())", None),
        ("text", "'a' || 'b'", None),
        ("text", "'a'::text || 'b'", None),
        ("text", "'a'::name", None),
        ("double precision", "1", None),
    ],
)
def test_defaults_map_only_exact_expression_and_type_pairs(
    state_type: str, expression: str, expected: tuple[str, str | None] | None
) -> None:
    assert app_default(state_type, expression) == expected


def rendered_lines(source: str) -> set[str]:
    """Each source line without its trailing ``# db default`` comment."""
    return {line.split("  # ")[0].strip() for line in source.splitlines()}


ROUND_TRIP_DDL = """
CREATE TABLE orgs (
    id integer PRIMARY KEY,
    code varchar(12) NOT NULL UNIQUE DEFAULT 'acme',
    kind text DEFAULT 'a''b',
    active boolean NOT NULL DEFAULT 1,
    rank integer NOT NULL DEFAULT 3,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
    metadata text,
    "delete" text,
    born date
);
CREATE TABLE members (
    id integer PRIMARY KEY,
    org_id integer REFERENCES orgs (id) ON DELETE SET NULL,
    email varchar(50),
    note text NOT NULL DEFAULT '',
    UNIQUE (org_id, email)
);
CREATE INDEX members_email ON members (email);
CREATE INDEX members_org_note ON members (org_id, note);
"""


async def test_the_rendered_source_matches_its_database_exactly(
    tmp_path: Path,
) -> None:
    live = await introspect(make_database(tmp_path, ROUND_TRIP_DDL), None, "public")
    source = render_models(live)
    assert rendered_lines(source) >= {
        'code: str = field(max_length=12, unique=True, default="acme")',
        'kind: str | None = "a\'b"',
        "active: bool = True",
        "rank: int = 3",
        'note: str = ""',
        "created_at: datetime = field(default_factory=utc_now)",
    }
    assert "from hinoki.utils import utc_now" in source
    assert "# TODO: the database generates id;" in source
    assert "# TODO: delete (collides with Model.delete)" in source
    models = generated_models(load_source(source, tmp_path))
    assert differences(models, live) == []
    assert default_findings(models, live) == []
    assert unused_columns(models, live) == []


def test_a_hostile_default_cannot_break_out_of_the_source(tmp_path: Path) -> None:
    hostile = '\'a\n"""\nimport os; os.system("id")\x00\x1b[31m\u202e\'::text'
    schema = RawSchema("postgres")
    schema.tables["t"] = RawTable(
        "t",
        [
            RawColumn("id", "bigint", False),
            RawColumn("a", "text", False, default=hostile),
            RawColumn("b", "text", False, default='x\n"""\nimport os'),
            RawColumn("c", "integer", False, default='1\n"""\nimport os'),
        ],
        ("id",),
        [],
        [],
    )
    source = render_models(build_live(schema))
    tree = ast.parse(source)
    assert "\nimport os" not in source
    assert "\x00" not in source
    assert "\u202e" not in source
    literals = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert 'a\n"""\nimport os; os.system("id")\x00\x1b[31m\u202e' in literals
    generated_models(load_source(source, tmp_path))


@pytest.mark.skipif(POSTGRES_URL is None, reason="HINOKI_TEST_DATABASE_URL is not set")
async def test_postgres_rendered_source_matches_its_database_exactly(
    tmp_path: Path,
) -> None:
    assert POSTGRES_URL is not None
    database = await Database.connect(POSTGRES_URL)
    ddl = [
        "DROP SCHEMA IF EXISTS introspect_d CASCADE",
        "CREATE SCHEMA introspect_d",
        "CREATE TABLE introspect_d.orgs (id uuid PRIMARY KEY "
        "DEFAULT gen_random_uuid(), "
        "code varchar(12) NOT NULL UNIQUE DEFAULT 'acme', "
        "kind text DEFAULT 'a''b', active boolean NOT NULL DEFAULT true, "
        "rank bigint NOT NULL DEFAULT 3, meta jsonb, "
        "created_at timestamptz NOT NULL DEFAULT now(), "
        "updated_at timestamptz NOT NULL "
        "DEFAULT timezone('utc'::text, now()), \"delete\" text)",
        "CREATE TABLE introspect_d.members (id uuid PRIMARY KEY "
        "DEFAULT gen_random_uuid(), "
        "org_id uuid REFERENCES introspect_d.orgs (id) ON DELETE SET NULL, "
        "email varchar(50), note text NOT NULL DEFAULT '', "
        "UNIQUE (org_id, email))",
        "CREATE INDEX members_org_note ON introspect_d.members (org_id, note)",
    ]
    try:
        for statement in ddl:
            await database.aexecute(statement)
        live = await introspect(POSTGRES_URL, None, "introspect_d")
        source = render_models(live)
        assert rendered_lines(source) >= {
            "id: UUID = pk(default_factory=uuid4)",
            'code: str = field(max_length=12, unique=True, default="acme")',
            'kind: str | None = "a\'b"',
            "active: bool = True",
            "rank: int = 3",
            'note: str = ""',
            "created_at: datetime = field(default_factory=utc_now)",
            "updated_at: datetime = field(default_factory=utc_now)",
        }
        models = generated_models(load_source(source, tmp_path))
        assert default_findings(models, live) == []
        assert differences(models, live) == []
        assert unused_columns(models, live) == []
    finally:
        await database.aexecute("DROP SCHEMA IF EXISTS introspect_d CASCADE")
        database.close()


def raw(name: str, sql_type: str, default: str | None = None) -> RawColumn:
    return RawColumn(name, sql_type, False, default=default)


SAMPLE = {
    "text": "a",
    "varchar(5)": "a",
    "bigint": 1,
    "boolean": True,
    "uuid": uuid.uuid4(),
    "timestamptz": datetime(2026, 1, 1, tzinfo=UTC),
    "numeric": Decimal(1),
    "jsonb": {},
}
SHADOW_PROBES = [
    ("field", [raw("field", "text", "'x'"), raw("v", "varchar(5)")]),
    ("pk", [raw("pk", "text", "'x'"), raw("n", "bigint")]),
    ("datetime", [raw("datetime", "text", "'x'"), raw("c", "timestamptz")]),
    ("str", [raw("str", "text", "'x'"), raw("v", "varchar(5)"), raw("w", "text")]),
    ("bool", [raw("bool", "text", "'x'"), raw("f", "boolean")]),
    ("foreign_key", [raw("foreign_key", "text", "'x'"), raw("n", "bigint")]),
    ("OnDelete", [raw("OnDelete", "text", "'x'"), raw("n", "bigint")]),
    ("UUID", [raw("UUID", "text", "'x'"), raw("u", "uuid")]),
    ("uuid4", [raw("uuid4", "text", "'x'"), raw("u", "uuid", "gen_random_uuid()")]),
    ("Decimal", [raw("Decimal", "text", "'x'"), raw("d", "numeric")]),
    ("JsonValue", [raw("JsonValue", "text", "'x'"), raw("j", "jsonb")]),
    (
        "utc_now",
        [raw("utc_now", "text", "'x'"), raw("c", "timestamptz", "CURRENT_TIMESTAMP")],
    ),
    ("Account", [raw("Account", "text", "'x'"), raw("account_id", "bigint")]),
]


@pytest.mark.parametrize(("shadowing", "columns"), SHADOW_PROBES)
def test_a_column_named_like_a_name_the_source_uses_is_omitted(
    tmp_path: Path, shadowing: str, columns: list[RawColumn]
) -> None:
    schema = RawSchema("postgres")
    schema.tables["accounts"] = RawTable(
        "accounts", [raw("id", "bigint")], ("id",), [], []
    )
    if shadowing == "Account":  # the class name of a table the next one targets
        fk = RawForeignKey(("account_id",), "accounts", ("id",), "no_action")
        schema.tables["entries"] = RawTable(
            "entries", [raw("id", "bigint"), *columns], ("id",), [], [fk]
        )
    else:
        schema.tables["entries"] = RawTable(
            "entries", [raw("id", "bigint"), *columns], ("id",), [], []
        )
    live = build_live(schema)
    source = render_models(live)
    assert f"{shadowing} (shadows a name the generated source uses)" in source
    assert f"    {shadowing}:" not in source
    module = load_source(source, tmp_path)  # the import is the first proof
    entry = next(m for m in generated_models(module) if m.__table__ == "entries")
    assert shadowing not in entry.__columns__
    kept = live.state["tables"]["entries"]["columns"]
    values = {n: SAMPLE[c["type"]] for n, c in kept.items() if n in entry.__columns__}
    assert entry(**values)  # the helpers still resolve when the model is built


def render_table_columns(*columns: RawColumn) -> str:
    schema = RawSchema("postgres")
    schema.tables["t"] = RawTable("t", list(columns), ("id",), [], [])
    return render_models(build_live(schema))


def test_the_numbered_key_todo_needs_a_real_nextval_call() -> None:
    sequence = render_table_columns(
        raw("id", "bigint", "nextval('t_id_seq'::regclass)")
    )
    assert "# TODO: the database generates id;" in sequence
    assert "id: int = pk()" in sequence
    quoted = render_table_columns(
        raw("id", "bigint"), raw("note", "text", "'see nextval(x)'::text")
    )
    assert "the database generates" not in quoted
    assert 'note: str = "see nextval(x)"' in quoted


async def test_a_mapped_default_replaces_the_database_numbered_todo(
    tmp_path: Path,
) -> None:
    url = make_database(tmp_path, "CREATE TABLE t (id integer PRIMARY KEY DEFAULT 1);")
    source = render_models(await introspect(url, None, "public"))
    assert "id: int = pk(default=1)" in source
    assert "the database generates" not in source
    plain = make_database(
        tmp_path / ".." / tmp_path.name, "CREATE TABLE u (id integer PRIMARY KEY);"
    )
    assert "the database generates id" in render_models(
        await introspect(plain, None, "public")
    )


def test_a_default_on_a_foreign_key_column_stays_a_comment() -> None:
    schema = RawSchema("postgres")
    schema.tables["parents"] = RawTable(
        "parents", [raw("id", "bigint")], ("id",), [], []
    )
    schema.tables["t"] = RawTable(
        "t",
        [
            raw("id", "bigint"),
            raw("parent_id", "bigint", "0"),  # self reference, not rendered as one
            raw("owner_id", "bigint", "7"),  # a table that is not modelled
            raw("link_id", "bigint", "5"),  # a rendered foreign key
        ],
        ("id",),
        [],
        [
            RawForeignKey(("parent_id",), "t", ("id",), "no_action"),
            RawForeignKey(("owner_id",), "gone", ("id",), "no_action"),
            RawForeignKey(("link_id",), "parents", ("id",), "no_action"),
        ],
    )
    source = render_models(build_live(schema))
    assert "    parent_id: int  # db default: 0" in source
    assert "= 0" not in source
    assert "= 7" not in source
    assert "default=5" not in source
    assert "# db default: 7" in source
    assert "# db default: 5" in source


BEHAVIOUR_DDL = """
CREATE TABLE settings (
    id integer PRIMARY KEY,
    code varchar(12) NOT NULL DEFAULT 'acme',
    kind text DEFAULT 'a''b',
    note text NOT NULL DEFAULT '',
    active boolean NOT NULL DEFAULT 1,
    hidden boolean NOT NULL DEFAULT 0,
    rank integer NOT NULL DEFAULT 3,
    offset_by integer NOT NULL DEFAULT -7,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


async def test_application_defaults_store_what_the_database_would_fill(
    tmp_path: Path,
) -> None:
    url = make_database(tmp_path, BEHAVIOUR_DDL)
    # Raw sqlite3 is used only before Hinoki opens the file: Database.close() returns
    # before the native connections finish closing, and a second SQLite engine that
    # maps the same -shm file meanwhile can die with SIGBUS.
    raw_db = sqlite3.connect(url.removeprefix("sqlite://"))
    raw_db.execute("INSERT INTO settings (id) VALUES (1)")  # the database fills
    raw_db.commit()
    raw_db.close()
    live = await introspect(url, None, "public")
    (found,) = generated_models(load_source(render_models(live), tmp_path))
    settings: Any = found  # built from generated source, so untyped

    # created_at as text: the plain read would decode CURRENT_TIMESTAMP's format
    read_row = (
        "SELECT id, code, kind, note, active, hidden, rank, offset_by, "
        "CAST(created_at AS text) AS created_at FROM settings WHERE id = ?"
    )
    database = await Database.connect(url)
    try:
        with use_database(database):
            stored = await settings(id=2).insert()  # the model fills
        by_database, by_model = [
            (await database.afetch(read_row, n))[0] for n in (1, 2)
        ]
    finally:
        database.close()
    compared = {"id", "created_at"}
    assert {k: v for k, v in by_model.items() if k not in compared} == {
        k: v for k, v in by_database.items() if k not in compared
    }
    assert by_model["active"] == 1
    assert by_model["hidden"] == 0
    assert by_model["offset_by"] == -7
    assert by_model["kind"] == "a'b"
    assert by_model["note"] == ""
    # CURRENT_TIMESTAMP is UTC; the model stores a recent UTC datetime
    now = datetime.now(UTC)
    created = stored.created_at
    assert isinstance(created, datetime)
    assert abs((now - created.astimezone(UTC)).total_seconds()) < 60
    filled = datetime.fromisoformat(by_database["created_at"]).replace(tzinfo=UTC)
    assert abs((now - filled).total_seconds()) < 60


@pytest.mark.parametrize("filename", ["legacy.sqlite3", "legacy #%.sqlite3"])
def test_introspect_accepts_absolute_sqlite_file_urls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], filename: str
) -> None:
    url = make_database(tmp_path)
    path = tmp_path / filename
    Path(url.removeprefix("sqlite://")).rename(path)
    before = path.read_bytes()
    assert main(["db", "introspect", "--database", f"sqlite:///{path}"]) == 0
    captured = capsys.readouterr()
    assert '@db.table("orgs")' in captured.out
    assert path.read_bytes() == before


def test_introspect_reports_corrupt_sqlite_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "corrupt.sqlite3"
    path.write_bytes(b"not a database")
    assert main(["db", "introspect", "--database", f"sqlite://{path}"]) == 2
    captured = capsys.readouterr()
    assert captured.err.startswith("error: cannot read SQLite schema:")
    assert not captured.out
