"""Read a live database into the migration-state shape, without changing it.

``read_schema`` runs only ``SELECT`` statements (a read-only transaction on
PostgreSQL) and returns a neutral ``RawSchema``. ``build_live`` turns that into
the same JSON shape as ``table_state`` plus the facts a state cannot hold
(database defaults, skipped tables, columns of unknown type). The second step
takes no database, so it is the part tests and the drift check can run on a
fake introspection result.
"""

from __future__ import annotations

import dataclasses
import keyword
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

from hinoki.errors import MigrationError
from hinoki.orm.migrations import State
from hinoki.orm.model import field_name_problem
from hinoki.orm.naming import MIGRATION_LEDGER
from hinoki.sourcenames import usable_identifier

if TYPE_CHECKING:
    from hinoki.db import Database


class Reader(Protocol):
    """What ``read_schema`` needs: a dialect and read-only ``afetch``."""

    @property
    def dialect(self) -> str: ...

    async def afetch(self, sql: str, *params: Any) -> list[Any]: ...


class ReadOnlySqlite:
    """A SQLite file opened ``mode=ro``: no write, no journal-mode change, no
    new file. (``Database`` switches a file to WAL when it connects.)"""

    dialect = "sqlite"

    def __init__(self, path: str) -> None:
        uri = (
            f"file:{path}"
            if path in {"", ":memory:"}
            else Path(path).absolute().as_uri()
        )
        try:
            self._connection = sqlite3.connect(f"{uri}?mode=ro", uri=True)
        except sqlite3.Error as error:
            raise MigrationError(f"cannot open SQLite database: {error}") from None
        self._connection.row_factory = sqlite3.Row

    async def afetch(self, sql: str, *params: Any) -> list[Any]:
        try:
            cursor = self._connection.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]
        except sqlite3.Error as error:
            raise MigrationError(f"cannot read SQLite schema: {error}") from None

    def close(self) -> None:
        self._connection.close()


def source_name_problem(name: str) -> str | None:
    """Why generated model source cannot declare ``name`` as a field.

    The model rule (``field_name_problem``) plus the emission rule: the source
    only carries plain ASCII names that are not Python keywords.
    """
    if not usable_identifier(name):
        if keyword.iskeyword(name):
            return "a Python keyword"
        return "not a plain identifier" if name.isascii() else "not a plain ASCII name"
    return field_name_problem(name)


ON_DELETE = {
    "NO ACTION": "no_action",
    "RESTRICT": "restrict",
    "CASCADE": "cascade",
    "SET NULL": "set_null",
}
PG_ON_DELETE = {"a": "no_action", "r": "restrict", "c": "cascade", "n": "set_null"}
SEPARATOR = "\x1f"
PARTIAL_INDEX_NOTE = "a partial or expression index was skipped"
_VARCHAR = re.compile(
    r"^(?:varchar|character varying|nvarchar|char|character)"
    r"\s*\(\s*(\d+)\s*\)$"
)
SIMPLE_TYPES = {
    "text": "text",
    "longtext": "longtext",
    "clob": "text",
    "uuid": "uuid",
    "boolean": "boolean",
    "bool": "boolean",
    "bigint": "bigint",
    "integer": "bigint",
    "int": "bigint",
    "int4": "bigint",
    "int8": "bigint",
    "smallint": "bigint",
    "serial": "bigint",
    "bigserial": "bigint",
    "double precision": "double precision",
    "float8": "double precision",
    "float": "double precision",
    "real": "double precision",
    "numeric": "numeric",
    "decimal": "numeric",
    "bytea": "bytea",
    "blob": "bytea",
    "timestamptz": "timestamptz",
    "timestamp with time zone": "timestamptz",
    "datetime": "timestamptz",
    "timestamp": "timestamptz",
    "json": "jsonb",
    "jsonb": "jsonb",
    "jsontext": "jsonb",
}


@dataclasses.dataclass(frozen=True, slots=True)
class RawColumn:
    name: str
    sql_type: str  # as the database reports it, e.g. "character varying"
    nullable: bool
    length: int | None = None
    default: str | None = None
    # Why the database fills the column: "identity always", "identity by
    # default", "generated" (stored or virtual: PostgreSQL does not say which)
    # or "rowid" (a SQLite integer key).
    generated: str | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class RawIndex:
    columns: tuple[str, ...]
    unique: bool


@dataclasses.dataclass(frozen=True, slots=True)
class RawForeignKey:
    columns: tuple[str, ...]
    table: str
    ref_columns: tuple[str, ...]  # empty: the referenced table's primary key
    on_delete: str  # "no_action", "restrict", "cascade", "set_null" or another rule


@dataclasses.dataclass(slots=True)
class RawTable:
    name: str
    columns: list[RawColumn] = dataclasses.field(default_factory=list)
    primary_key: tuple[str, ...] = ()
    indexes: list[RawIndex] = dataclasses.field(default_factory=list)
    foreign_keys: list[RawForeignKey] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(slots=True)
class RawSchema:
    dialect: str
    tables: dict[str, RawTable] = dataclasses.field(default_factory=dict)
    skipped: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True, slots=True)
class Live:
    """A live schema: the migration state plus what a state cannot hold."""

    state: State
    defaults: dict[str, dict[str, str]]  # table -> column -> database default
    unsupported: dict[str, dict[str, str]]  # table -> column -> SQL type, omitted
    skipped: tuple[str, ...]  # "table: why", never part of the state
    notes: dict[str, tuple[str, ...]]  # table -> remarks (partial indexes, ...)
    # table -> column -> why its name cannot be a model field; the column stays
    # in ``state`` (and in the drift comparison) all the same
    names: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    # table -> column -> how the database generates it (see ``RawColumn``)
    generated: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)
    # table -> columns that are part of any foreign key in the database, whether
    # or not the state carries it (a self reference or an unmodelled target is
    # skipped there)
    keyed: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict)
    # the database dialect ("postgres", "sqlite", "mysql"), for the type families
    # that are only compatible on one of them
    dialect: str = ""


# How a database fills a column itself, and then refuses or ignores the value
# Hinoki sends. A SQLite rowid alias accepts it, so it is not in this set.
GENERATED = "generated"
GENERATED_BY_DATABASE = frozenset({"identity always", GENERATED})


def column_type(column: RawColumn) -> str | None:
    """The migration-state type of a column, or ``None`` when it has none."""
    sql = " ".join(column.sql_type.lower().split())
    found = _VARCHAR.match(sql)
    if found:
        return f"varchar({found.group(1)})"
    if sql in {"character varying", "varchar", "nvarchar", "char", "character"}:
        return f"varchar({column.length})" if column.length else "text"
    base = sql.split("(", maxsplit=1)[0].strip()
    return SIMPLE_TYPES.get(base)


def _column_state(column: RawColumn, state_type: str) -> State:
    return {
        "type": state_type,
        "nullable": column.nullable,
        "primary_key": False,
        "unique": False,
        "references": None,
    }


def _usable(table: RawTable) -> str | None:
    """Why ``table`` cannot be a model, or ``None``."""
    if not table.primary_key:
        return "no primary key"
    if len(table.primary_key) > 1:
        return "composite primary key"
    return None


def _columns_of(
    table: RawTable,
) -> tuple[State, dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    columns: State = {}
    unsupported: dict[str, str] = {}
    names: dict[str, str] = {}
    defaults = {c.name: c.default for c in table.columns if c.default is not None}
    generated = {c.name: c.generated for c in table.columns if c.generated}
    for raw in table.columns:
        problem = source_name_problem(raw.name)
        if problem:
            names[raw.name] = problem
        state_type = column_type(raw)
        if state_type is None:
            unsupported[raw.name] = raw.sql_type
        else:
            columns[raw.name] = _column_state(raw, state_type)
    key = table.primary_key[0]
    if key in columns:
        columns[key]["primary_key"] = True
        columns[key]["nullable"] = False
    return columns, unsupported, defaults, names, generated


def _indexes_of(
    table: RawTable, columns: State
) -> tuple[list[list[str]], list[list[str]], list[str]]:
    unique: list[list[str]] = []
    indexes: list[list[str]] = []
    notes: list[str] = []
    for index in table.indexes:
        names = list(index.columns)
        if not all(name in columns for name in names):
            notes.append(f"index on {', '.join(names)} skipped")
        elif index.unique and len(names) == 1:
            columns[names[0]]["unique"] = True
        else:
            (unique if index.unique else indexes).append(names)
    return sorted(unique), sorted(indexes), notes


def _table_state(
    table: RawTable, tables: dict[str, RawTable], usable: set[str]
) -> tuple[
    State, dict[str, str], dict[str, str], dict[str, str], dict[str, str], list[str]
]:
    columns, unsupported, defaults, names, generated = _columns_of(table)
    unique, indexes, notes = _indexes_of(table, columns)
    notes = [*table.notes, *notes]
    for fk in table.foreign_keys:
        problem = _foreign_key_problem(fk, table, columns, tables, usable)
        if problem:
            notes.append(f"{_label(fk)} skipped ({problem})")
        else:
            target = tables[fk.table]
            columns[fk.columns[0]]["references"] = {
                "table": fk.table,
                "column": target.primary_key[0],
                "on_delete": fk.on_delete,
            }
    state: State = {"columns": columns, "unique": unique, "indexes": indexes}
    return state, defaults, unsupported, names, generated, notes


def _label(fk: RawForeignKey) -> str:
    return f"foreign key {', '.join(fk.columns)} -> {fk.table}"


def _foreign_key_problem(
    fk: RawForeignKey,
    table: RawTable,
    columns: State,
    tables: dict[str, RawTable],
    usable: set[str],
) -> str:
    """Why ``fk`` cannot be a model foreign key, or ``""``."""
    problem = ""
    if len(fk.columns) != 1 or fk.columns[0] not in columns:
        problem = "composite or unsupported column"
    elif fk.table not in usable:
        problem = "referenced table is not modelled"
    elif fk.table == table.name:
        problem = "a model cannot reference itself"
    elif fk.ref_columns and fk.ref_columns[0] != tables[fk.table].primary_key[0]:
        problem = "not to the primary key"
    elif fk.on_delete not in set(ON_DELETE.values()):
        problem = f"unsupported rule ON DELETE {fk.on_delete}"
    return problem


def _json_notes(table: RawTable, columns: State) -> list[str]:
    """Remarks on PostgreSQL ``json`` columns, which cannot be compared."""
    return [
        f"{column.name} is a PostgreSQL json column: filtering by value and "
        "ordering fail on it; change it to jsonb to compare values"
        for column in table.columns
        if column.name in columns and column.sql_type.lower() == "json"
    ]


def _keyed(tables: dict[str, RawTable], usable: set[str]) -> dict[str, frozenset[str]]:
    """Per table, the columns that are part of any foreign key."""
    found = {
        name: frozenset(c for fk in tables[name].foreign_keys for c in fk.columns)
        for name in sorted(usable)
    }
    return {name: columns for name, columns in found.items() if columns}


def build_live(raw: RawSchema, tables: set[str] | None = None) -> Live:
    """The live state of ``raw`` (only ``tables`` when given), deterministic."""
    selected = {
        name: table
        for name, table in sorted(raw.tables.items())
        if tables is None or name in tables
    }
    skipped = list(raw.skipped)
    usable: set[str] = set()
    for name, table in selected.items():
        reason = _usable(table)
        if reason:
            skipped.append(f"{name}: {reason}")
        else:
            usable.add(name)
    state_tables: State = {}
    defaults: dict[str, dict[str, str]] = {}
    unsupported: dict[str, dict[str, str]] = {}
    names: dict[str, dict[str, str]] = {}
    generated: dict[str, dict[str, str]] = {}
    notes: dict[str, tuple[str, ...]] = {}
    for name in sorted(usable):
        built, *found, found_notes = _table_state(selected[name], selected, usable)
        state_tables[name] = built
        if raw.dialect == "postgres":
            found_notes += _json_notes(selected[name], built["columns"])
        for bucket, facts in zip(
            (defaults, unsupported, names, generated), found, strict=True
        ):
            if facts:
                bucket[name] = facts
        if found_notes:
            notes[name] = tuple(found_notes)
    return Live(
        {"tables": state_tables},
        defaults,
        unsupported,
        tuple(sorted(skipped)),
        notes,
        names,
        generated,
        _keyed(selected, usable),
        raw.dialect,
    )


async def read_schema(
    database: ReadOnlySqlite | Database,
    schema: str = "public",
    only: set[str] | None = None,
) -> RawSchema:
    """Read ``database`` without changing it."""
    dialect = database.dialect
    if dialect == "sqlite":
        return await _read_sqlite(database, only)
    if dialect == "postgres":
        return await _read_postgres(cast("Database", database), schema, only)
    raise MigrationError(
        f"hinoki db introspect supports PostgreSQL and SQLite, not {dialect}"
    )


async def _read_sqlite(database: Reader, only: set[str] | None) -> RawSchema:
    raw = RawSchema("sqlite")
    rows = await database.afetch(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') "
        "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY name"
    )
    for row in rows:
        name = str(row["name"])
        if name == MIGRATION_LEDGER or (only is not None and name not in only):
            continue
        if row["type"] != "table":
            raw.skipped.append(f"{name}: view")
            continue
        raw.tables[name] = await _sqlite_table(database, name)
    return raw


SQLITE_GENERATED = frozenset({2, 3})  # 2 virtual, 3 stored
SQLITE_NO_XINFO_NOTE = (
    "generated columns were not read (this SQLite has no pragma_table_xinfo)"
)


async def _sqlite_info(database: Reader, name: str) -> tuple[list[Any], bool]:
    """The table's columns and whether ``hidden`` (generated columns) was read."""
    try:
        rows = await database.afetch(
            'SELECT name, type, "notnull", dflt_value, pk, hidden '
            "FROM pragma_table_xinfo(?) ORDER BY cid",
            name,
        )
    except sqlite3.OperationalError:  # SQLite before 3.26
        rows = await database.afetch(
            'SELECT name, type, "notnull", dflt_value, pk, 0 AS hidden '
            "FROM pragma_table_info(?) ORDER BY cid",
            name,
        )
        return rows, False
    return [row for row in rows if row["hidden"] != 1], True  # 1: virtual table


async def _sqlite_table(database: Reader, name: str) -> RawTable:
    table = RawTable(name)
    info, has_hidden = await _sqlite_info(database, name)
    if not has_hidden:
        table.notes.append(SQLITE_NO_XINFO_NOTE)
    # A key index exists only for a WITHOUT ROWID table (or a non-integer key).
    key_index = bool(
        await database.afetch(
            "SELECT 1 FROM pragma_index_list(?) WHERE origin = 'pk'", name
        )
    )
    keyed = [row for row in info if row["pk"]]
    for row in info:
        table.columns.append(
            RawColumn(
                str(row["name"]),
                str(row["type"] or ""),
                not row["notnull"],
                None,
                None if row["dflt_value"] is None else str(row["dflt_value"]),
                _sqlite_generated(row, keyed, key_index),
            )
        )
    table.primary_key = tuple(
        str(row["name"]) for row in sorted(keyed, key=lambda row: int(row["pk"]))
    )
    indexes, index_notes = await _sqlite_indexes(database, name)
    table.indexes = indexes
    table.notes.extend(index_notes)
    table.foreign_keys = await _sqlite_foreign_keys(database, name)
    return table


def _sqlite_generated(row: Any, keyed: list[Any], key_index: bool) -> str | None:
    """``generated`` for a generated column, ``rowid`` for the alias of SQLite's
    row id: the only key, of declared type INTEGER (in any case), in a table that
    is not WITHOUT ROWID (which is the one with a key index)."""
    if row["hidden"] in SQLITE_GENERATED:
        return GENERATED
    if (
        len(keyed) == 1
        and row["pk"]
        and not key_index
        and str(row["type"] or "").strip().lower() == "integer"
    ):
        return "rowid"
    return None


async def _sqlite_indexes(
    database: Reader, name: str
) -> tuple[list[RawIndex], list[str]]:
    found: list[RawIndex] = []
    notes: list[str] = []
    for index in await database.afetch(
        'SELECT name, "unique", origin, partial FROM pragma_index_list(?) '
        "ORDER BY name",
        name,
    ):
        if index["origin"] == "pk":
            continue
        if index["partial"]:
            notes.append(PARTIAL_INDEX_NOTE)
            continue
        columns = await database.afetch(
            "SELECT name FROM pragma_index_info(?) ORDER BY seqno", index["name"]
        )
        if any(column["name"] is None for column in columns):
            notes.append(PARTIAL_INDEX_NOTE)  # an expression index
            continue
        found.append(
            RawIndex(
                tuple(str(column["name"]) for column in columns), bool(index["unique"])
            )
        )
    return found, list(dict.fromkeys(notes))


async def _sqlite_foreign_keys(database: Reader, name: str) -> list[RawForeignKey]:
    groups: dict[int, list[Any]] = {}
    for row in await database.afetch(
        'SELECT id, seq, "table", "from", "to", on_delete '
        "FROM pragma_foreign_key_list(?) ORDER BY id, seq",
        name,
    ):
        groups.setdefault(int(row["id"]), []).append(row)
    found: list[RawForeignKey] = []
    for rows in groups.values():
        rule = str(rows[0]["on_delete"]).upper()
        found.append(
            RawForeignKey(
                tuple(str(r["from"]) for r in rows),
                str(rows[0]["table"]),
                tuple(str(r["to"]) for r in rows if r["to"] is not None),
                ON_DELETE.get(rule, rule.lower().replace(" ", "_")),
            )
        )
    return found


PG_TABLES = (
    "SELECT c.relname AS name, c.relkind::text AS kind, c.relispartition AS part "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = $1 AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
    "ORDER BY c.relname"
)
PG_COLUMNS = (
    "SELECT table_name, column_name, data_type, is_nullable, "
    "character_maximum_length AS length, column_default{extra} "
    "FROM information_schema.columns WHERE table_schema = $1 "
    "ORDER BY table_name, ordinal_position"
)
# Identity columns are read from PostgreSQL 10 and generated columns from 12;
# the query asks only for what the server supports, so a missing column never
# fails the whole read.
PG_IDENTITY_VERSION = 100000
PG_GENERATED_VERSION = 120000
PG_IDENTITY_COLUMNS = ", is_identity, identity_generation"
PG_GENERATED_COLUMN = ", is_generated"


def pg_columns_query(version: int) -> str:
    """The columns query for a server of ``server_version_num`` ``version``."""
    extra = ""
    if version >= PG_IDENTITY_VERSION:
        extra += PG_IDENTITY_COLUMNS
    if version >= PG_GENERATED_VERSION:
        extra += PG_GENERATED_COLUMN
    return PG_COLUMNS.format(extra=extra)


PG_COLUMN_LIST = (
    "(SELECT string_agg(a.attname, chr(31) ORDER BY k.ord) "
    "FROM unnest({keys}) WITH ORDINALITY AS k(attnum, ord) "
    "JOIN pg_attribute a ON a.attrelid = {rel} AND a.attnum = k.attnum)"
)
PG_CONSTRAINTS = (
    "SELECT rel.relname AS table_name, c.contype::text AS kind, "
    + PG_COLUMN_LIST.format(keys="c.conkey", rel="c.conrelid")
    + " AS columns, frel.relname AS ref_table, "
    + PG_COLUMN_LIST.format(keys="c.confkey", rel="c.confrelid")
    + " AS ref_columns, c.confdeltype::text AS on_delete "
    "FROM pg_constraint c JOIN pg_class rel ON rel.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = rel.relnamespace "
    "LEFT JOIN pg_class frel ON frel.oid = c.confrelid "
    "WHERE n.nspname = $1 AND c.contype IN ('p', 'f') "
    "ORDER BY rel.relname, c.conname"
)
PG_INDEXES = (
    "SELECT t.relname AS table_name, ix.indisunique AS is_unique, "
    "(ix.indpred IS NOT NULL OR ix.indexprs IS NOT NULL) AS special, "
    + PG_COLUMN_LIST.format(keys="ix.indkey::int2[]", rel="t.oid")
    + " AS columns "
    "FROM pg_index ix JOIN pg_class t ON t.oid = ix.indrelid "
    "JOIN pg_class i ON i.oid = ix.indexrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE n.nspname = $1 AND t.relkind IN ('r', 'p') AND NOT ix.indisprimary "
    "ORDER BY t.relname, i.relname"
)


async def _read_postgres(
    database: Database, schema: str, only: set[str] | None
) -> RawSchema:
    raw = RawSchema("postgres")
    async with database.atomic():
        await database.aexecute("SET TRANSACTION READ ONLY")
        relations = await database.afetch(PG_TABLES, schema)
        version = int(
            (await database.afetch("SHOW server_version_num"))[0]["server_version_num"]
        )
        columns = await database.afetch(pg_columns_query(version), schema)
        constraints = await database.afetch(PG_CONSTRAINTS, schema)
        indexes = await database.afetch(PG_INDEXES, schema)
    for row in relations:
        name = str(row["name"])
        if name == MIGRATION_LEDGER or (only is not None and name not in only):
            continue
        if row["kind"] != "r" or row["part"]:
            kind = (
                "partition"
                if row["part"]
                else {"p": "partitioned table"}.get(str(row["kind"]), "view")
            )
            raw.skipped.append(f"{name}: {kind}")
        else:
            raw.tables[name] = RawTable(name)
    _pg_fill(raw, columns, constraints, indexes)
    return raw


def _pg_names(value: object) -> tuple[str, ...]:
    return tuple(str(value).split(SEPARATOR)) if value else ()


def _pg_fill(
    raw: RawSchema, columns: list[Any], constraints: list[Any], indexes: list[Any]
) -> None:
    for row in columns:
        table = raw.tables.get(str(row["table_name"]))
        if table is not None:
            table.columns.append(_pg_column(row))
    for row in constraints:
        table = raw.tables.get(str(row["table_name"]))
        if table is not None:
            _pg_constraint(table, row)
    for row in indexes:
        table = raw.tables.get(str(row["table_name"]))
        if table is None:
            continue
        if row["special"]:
            table.notes = list(dict.fromkeys([*table.notes, PARTIAL_INDEX_NOTE]))
        else:
            table.indexes.append(
                RawIndex(_pg_names(row["columns"]), bool(row["is_unique"]))
            )


def _pg_column(row: Any) -> RawColumn:
    return RawColumn(
        str(row["column_name"]),
        str(row["data_type"]),
        row["is_nullable"] == "YES",
        row["length"],
        row["column_default"],
        _pg_generated(row),
    )


def _pg_generated(row: Any) -> str | None:
    """How PostgreSQL generates the column; the identity and generation columns
    are absent from a row read on an older server."""
    if row.get("is_identity") == "YES":
        return f"identity {str(row['identity_generation']).lower()}"
    return GENERATED if row.get("is_generated") == "ALWAYS" else None


def _pg_constraint(table: RawTable, row: Any) -> None:
    if row["kind"] == "p":
        table.primary_key = _pg_names(row["columns"])
        return
    table.foreign_keys.append(
        RawForeignKey(
            _pg_names(row["columns"]),
            str(row["ref_table"]),
            _pg_names(row["ref_columns"]),
            PG_ON_DELETE.get(str(row["on_delete"]), "set_default"),
        )
    )
