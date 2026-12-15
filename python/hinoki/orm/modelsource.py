"""Render a live schema (``introspect.Live``) as Hinoki model source."""

from __future__ import annotations

import re
from typing import Any

from hinoki.orm.introspect import GENERATED_BY_DATABASE, Live
from hinoki.sourcenames import class_name as shared_class_name
from hinoki.sourcenames import comment, literal

PY_TYPES = {
    "text": "str",
    "longtext": "str",
    "uuid": "UUID",
    "boolean": "bool",
    "bigint": "int",
    "double precision": "float",
    "numeric": "Decimal",
    "bytea": "bytes",
    "timestamptz": "datetime",
    "jsonb": "JsonValue",
}
IMPORTS = {
    "UUID": "from uuid import UUID",
    "uuid4": "from uuid import uuid4",
    "utc_now": "from hinoki.utils import utc_now",
    "datetime": "from datetime import datetime",
    "Decimal": "from decimal import Decimal",
    "JsonValue": "from hinoki.schema import JsonValue",
}
# Names the generated module imports from the framework.
FRAMEWORK_NAMES = ("db", "Model", "OnDelete", "field", "foreign_key", "pk")
SHADOWS = "shadows a name the generated source uses"


def reserved_names() -> frozenset[str]:
    """Names the generated module reads as globals (annotation types, imported
    helpers, framework imports). A field of that name would shadow them for the
    lines that follow it in a class body."""
    types = {*PY_TYPES.values(), "str", "int"}  # varchar and the key type
    return frozenset({*types, *IMPORTS, *FRAMEWORK_NAMES})


# Database defaults the model can say in the application, found only by the
# pair (state type, whole expression after whitespace and case normalisation).
CURRENT_TIME = frozenset({"now()", "current_timestamp", "timezone('utc'::text,now())"})
RANDOM_UUID = frozenset({"gen_random_uuid()", "uuid_generate_v4()"})
BOOLEANS = {"true": "True", "false": "False", "1": "True", "0": "False"}
SQL_STRING = re.compile(
    r"'((?:[^']|'')*)'(?:::(?:text|character\s+varying(?:\(\d+\))?|varchar(?:\(\d+\))?))?",
    re.IGNORECASE | re.DOTALL,
)
NEXTVAL = re.compile(r"\s*nextval\s*\(", re.IGNORECASE)  # a call, not a quoted text
SQL_INTEGER = re.compile(
    r"([+-]?\d{1,18})|'([+-]?\d{1,18})'::(?:integer|bigint|smallint|int)",
    re.IGNORECASE,
)


def app_default(state_type: str, expression: str) -> tuple[str, str | None] | None:
    """The field option (``default=...`` or ``default_factory=...``) that says
    the same as a database default, with the import it needs; ``None`` when the
    pair is not one Hinoki can say exactly."""
    squashed = "".join(expression.lower().split())
    if state_type == "timestamptz" and squashed in CURRENT_TIME:
        return "default_factory=utc_now", "utc_now"
    if state_type == "uuid" and squashed in RANDOM_UUID:
        return "default_factory=uuid4", "uuid4"
    value = _literal_default(state_type, expression.strip(), squashed)
    return (f"default={value}", None) if value is not None else None


def _literal_default(state_type: str, text: str, squashed: str) -> str | None:
    """Python source of a boolean, integer or text literal default."""
    if state_type == "boolean":
        return BOOLEANS.get(squashed)
    if state_type == "bigint":
        number = SQL_INTEGER.fullmatch(text)
        return str(int(number.group(1) or number.group(2))) if number else None
    string = SQL_STRING.fullmatch(text)
    textual = state_type in ("text", "longtext") or state_type.startswith("varchar(")
    if string and textual:
        return literal(string.group(1).replace("''", "'"))
    return None


def python_type(state_type: str) -> str:
    return "str" if state_type.startswith("varchar") else PY_TYPES[state_type]


def class_name(table: str, taken: set[str]) -> str:
    return shared_class_name(table, taken, singular=True, fallback="Table")


def emission_order(tables: dict[str, Any]) -> list[str]:
    """Referenced tables first; a cycle is broken by name order."""
    order: list[str] = []
    pending = sorted(tables)
    while pending:
        ready = [t for t in pending if _targets(tables[t], t) <= set(order)]
        chosen = ready[0] if ready else pending[0]
        order.append(chosen)
        pending.remove(chosen)
    return order


def _targets(table: dict[str, Any], own: str) -> set[str]:
    return {
        ref["table"]
        for column in table["columns"].values()
        if (ref := column["references"]) is not None and ref["table"] != own
    }


def render_models(live: Live, source: str = "") -> str:
    """Python source for ``live``: one model per table, deterministic."""
    tables: dict[str, Any] = live.state["tables"]
    names: dict[str, str] = {}
    blocks: list[str] = []
    used: set[str] = set()
    order = emission_order(tables)
    classes: dict[str, str] = {}
    for table in order:
        classes[table] = class_name(table, set(classes.values()))
    reserved = reserved_names() | set(classes.values())
    unusable = {t: _unusable(t, tables[t]["columns"], live, reserved) for t in order}
    for table in order:
        names[table] = classes[table]
        block, found = _render_table(table, tables[table], names, live, unusable)
        blocks.append(block)
        used |= found
    header = _header(used, bool(tables), source, live)
    return header + "\n\n\n".join(blocks) + ("\n" if blocks else "")


def _header(used: set[str], any_table: bool, source: str, live: Live) -> str:
    safe_source = comment(source).replace("\\", "\\\\").replace('"', '\\"')
    lines = [
        '"""Models generated by ``hinoki db introspect``'
        + (f" from {safe_source}" if safe_source else "")
        + ".",
        "",
        "Review before use: database defaults, unknown column types and skipped",
        'tables are listed in comments."""',
        "",
    ]
    lines.extend(f"# skipped: {comment(entry)}" for entry in live.skipped)
    wanted = sorted(IMPORTS[name] for name in used if name in IMPORTS)
    imports = [line for line in wanted if not line.startswith("from hinoki")]
    own = [line for line in wanted if line.startswith("from hinoki")]
    framework = (
        sorted(
            [
                "from hinoki import db",
                "from hinoki.orm import " + ", ".join(FRAMEWORK_NAMES[1:]),
                *own,
            ]
        )
        if any_table
        else own
    )
    blocks = ["\n".join(group) for group in (lines, imports, framework) if group]
    return "\n\n".join(blocks) + "\n\n\n"


def _unusable(
    table: str, columns: dict[str, Any], live: Live, reserved: frozenset[str] | set[str]
) -> dict[str, str]:
    """Columns the source cannot declare, with the reason: names the model
    rejects or the source cannot carry, names it reads as globals, and columns
    the database fills."""
    shadowing = {name: SHADOWS for name in columns if name in reserved}
    return {**shadowing, **live.names.get(table, {}), **_generated(table, live)}


def _render_table(
    table: str,
    state: dict[str, Any],
    names: dict[str, str],
    live: Live,
    all_unusable: dict[str, dict[str, str]],
) -> tuple[str, set[str]]:
    used: set[str] = set()
    columns: dict[str, Any] = state["columns"]
    unusable = all_unusable[table]
    body: list[str] = []
    body.extend(f"    # TODO: {comment(note)}" for note in live.notes.get(table, ()))
    body.extend(_omitted(table, columns, unusable, live))
    decorators, skipped = _groups(table, state, unusable)
    body.extend(skipped)
    kept = 0
    for name, column in columns.items():
        if name in unusable:
            continue
        default = live.defaults.get(table, {}).get(name)
        mapped = _mapped_default(column, default, name in live.keyed.get(table, ()))
        line, found = _render_column(name, column, names, table, mapped)
        used |= found
        kept += 1
        body.extend(_database_numbered(table, name, live, mapped))
        body.append(line + (f"  # db default: {comment(default)}" if default else ""))
        body.extend(_dangling(table, column, all_unusable))
    if not kept:
        body.append("    pass")
    cls = names[table]
    text = "\n".join([*decorators, f"class {cls}(Model):", *body])
    return text, used


def _mapped_default(
    column: dict[str, Any], default: str | None, in_foreign_key: bool
) -> tuple[str, str | None] | None:
    """The application default for a column, ``None`` when there is none or the
    column is part of any foreign key, rendered or not (its default stays a comment)."""
    if not default or in_foreign_key:
        return None
    return app_default(column["type"], default)


def _database_numbered(
    table: str, name: str, live: Live, mapped: tuple[str, str | None] | None
) -> list[str]:
    """A TODO for a key the database numbers (sequence, identity by default or
    SQLite rowid): Hinoki writes every column, so the application supplies it.
    Not when the column already carries an application default."""
    how = live.generated.get(table, {}).get(name)
    default = live.defaults.get(table, {}).get(name, "")
    sequence = NEXTVAL.match(default) is not None
    if mapped is not None or (
        how not in {"identity by default", "rowid"} and not sequence
    ):
        return []
    return [
        f"    # TODO: the database generates {comment(name)}; Hinoki writes every "
        "column, so supply it in the application (see docs/models.md)"
    ]


def _generated(table: str, live: Live) -> dict[str, str]:
    """The columns the database fills and refuses a value for, with the reason."""
    return {
        name: "generated by the database"
        for name, how in live.generated.get(table, {}).items()
        if how in GENERATED_BY_DATABASE
    }


def _dangling(
    table: str, column: dict[str, Any], all_unusable: dict[str, dict[str, str]]
) -> list[str]:
    """A TODO when the foreign key targets a column that is omitted."""
    ref = column["references"]
    if ref is None or ref["table"] == table:
        return []
    if ref["column"] not in all_unusable.get(ref["table"], {}):
        return []
    return [
        f"    # TODO: {comment(ref['table'])}.{comment(ref['column'])} cannot be a "
        "field, so this class cannot be imported until that is fixed"
    ]


def _groups(
    table: str, state: dict[str, Any], unusable: dict[str, str]
) -> tuple[list[str], list[str]]:
    """Decorators for the unique groups and indexes, and TODO lines for those
    that touch a column the model cannot declare (it would not import)."""
    decorators = [f"@db.table({literal(table)})"]
    skipped: list[str] = []
    for key, decorator in (("unique", "unique"), ("indexes", "indexed")):
        for group in state[key]:
            if unusable.keys().isdisjoint(group):
                decorators.append(f"@db.{decorator}({_args(group)})")
            else:
                skipped.append(
                    f"    # TODO: {decorator} on {comment(', '.join(group))} "
                    "skipped (it touches a column that cannot be a field)"
                )
    return decorators, skipped


def _omitted(
    table: str, columns: dict[str, Any], unusable: dict[str, str], live: Live
) -> list[str]:
    """TODO lines for the columns a model cannot declare, with the reason."""
    lines: list[str] = []
    unreadable = live.unsupported.get(table, {})
    generated = _generated(table, live)
    for column in sorted(unreadable.keys() | unusable.keys()):
        if column in generated:
            line = (
                f"    # TODO: {comment(column)} is generated by the database and "
                "cannot be written; omitted"
            )
            lines.append(line + _omitted_suffix(columns, column))
            continue
        why = [unreadable[column]] if column in unreadable else []
        if column in unusable:
            why.append(unusable[column])
        line = (
            f"    # TODO: {comment(column)} ({comment(', '.join(why))}) "
            "cannot be a field; omitted"
        )
        lines.append(line + _omitted_suffix(columns, column))
    return lines


def _omitted_suffix(columns: dict[str, Any], column: str) -> str:
    suffix = ""
    if columns.get(column, {}).get("primary_key"):
        suffix += "; the class cannot be imported until a primary key is added"
    ref = columns.get(column, {}).get("references")
    if ref is not None:
        suffix += f" (so is its foreign key to {comment(ref['table'])})"
    return suffix


def _args(group: list[str]) -> str:
    return ", ".join(literal(name) for name in group)


def _render_column(
    name: str,
    column: dict[str, Any],
    names: dict[str, str],
    table: str,
    mapped: tuple[str, str | None] | None = None,
) -> tuple[str, set[str]]:
    py = python_type(column["type"])
    used = {w for w in re.findall(r"[A-Za-z]+", py) if w in IMPORTS}
    annotation = f"{py} | None" if column["nullable"] else py
    options: list[str] = []
    length = re.match(r"varchar\((\d+)\)", column["type"])
    if length:
        options.append(f"max_length={length.group(1)}")
    if column["type"] == "longtext":
        options.append("long_text=True")
    ref = column["references"]
    if ref is not None and ref["table"] in names and ref["table"] != table:
        target = names[ref["table"]]
        args = [target, f"on_delete=OnDelete.{ref['on_delete'].upper()}"]
        if column["unique"]:
            args.append("unique=True")
        return f"    {name}: {annotation} = foreign_key({', '.join(args)})", used
    suffix = ""
    if ref is not None:
        suffix = (
            f"  # TODO: references {comment(ref['table'])}."
            f"{comment(ref['column'])}, not rendered"
        )
    if mapped is not None and mapped[1]:
        used.add(mapped[1])
    if column["unique"] and not column["primary_key"]:
        options.append("unique=True")
    return _field_source(name, annotation, column, options, mapped) + suffix, used


def _field_source(
    name: str,
    annotation: str,
    column: dict[str, Any],
    options: list[str],
    mapped: tuple[str, str | None] | None,
) -> str:
    """``name: type`` plus ``= pk(...)``, ``= field(...)`` or a bare literal."""
    head = f"    {name}: {annotation}"
    option = mapped[0] if mapped else None
    if column["primary_key"]:
        return f"{head} = pk({', '.join([*options, *([option] if option else [])])})"
    if option is not None and not options and option.startswith("default="):
        return f"{head} = {option.removeprefix('default=')}"
    options = [*options, *([option] if option else [])]
    return f"{head} = field({', '.join(options)})" if options else head
