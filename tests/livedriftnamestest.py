"""``check --live`` and columns the live state cannot model by name or type."""

from __future__ import annotations

from datetime import date
from uuid import UUID

import pytest

from hinoki import Hinoki, db
from hinoki.errors import RegistrationError
from hinoki.jsonvalue import JsonValue
from hinoki.orm import Model, pk
from hinoki.orm.drift import unusable_columns, unused_columns
from hinoki.orm.introspect import (
    Live,
    RawColumn,
    RawSchema,
    RawTable,
    build_live,
    source_name_problem,
)
from hinoki.orm.model import field_name_problem
from hinoki.rules import Diagnostic, Models, Project


def drift(models: list[type[Model]], live: Live) -> tuple[list[Diagnostic], list[str]]:
    """What the rule reports for these models, and the unused live columns."""
    rule = Models.match_live_schema(match=__name__)
    found = list(rule.check(Project(Hinoki(), live=live)))
    return found, unused_columns(models, live)


@db.table("drift_notes")
class NoteWithMetadata(Model):
    id: UUID = pk()
    metadata: JsonValue | None = None


@db.table("drift_due")
class NoteWithDate(Model):
    id: UUID = pk()
    due: date | None = None


def live_schema(metadata: str = "jsonb", due: str = "date") -> Live:
    """Both tables of this module, with the given live column types."""
    schema = RawSchema("postgres")
    for table, column in (("drift_notes", "metadata"), ("drift_due", "due")):
        sql = metadata if column == "metadata" else due
        schema.tables[table] = RawTable(
            table,
            [RawColumn("id", "uuid", False), RawColumn(column, sql, True)],
            ("id",),
        )
    return build_live(schema)


def test_a_metadata_column_is_not_reported_missing() -> None:
    found, extras = drift([NoteWithMetadata, NoteWithDate], live_schema())
    assert [d.message for d in found if "metadata" in d.message] == []
    assert extras == []


def test_a_column_of_an_unreadable_type_is_not_reported_missing() -> None:
    found, extras = drift([NoteWithMetadata, NoteWithDate], live_schema())
    assert [d.message for d in found] == [
        "drift_due.due exists with database type date, which check --live "
        "cannot compare (models say text)"
    ]
    assert extras == []


def test_a_reserved_live_column_is_noted_once_and_never_a_violation() -> None:
    schema = RawSchema("postgres")
    for table, column in (("drift_notes", "metadata"), ("drift_due", "due")):
        schema.tables[table] = RawTable(
            table,
            [
                RawColumn("id", "uuid", False),
                RawColumn(column, "jsonb" if column == "metadata" else "date", True),
                RawColumn("returning", "text", True),
            ],
            ("id",),
        )
    live = build_live(schema)
    models = [NoteWithMetadata, NoteWithDate]
    found, extras = drift(models, live)
    assert [d.message for d in found] == [
        "drift_due.due exists with database type date, which check --live "
        "cannot compare (models say text)"
    ]
    assert extras == []  # `returning` is reported by unusable_columns instead
    assert unusable_columns(models, live) == [
        "drift_due.returning cannot be a model field "
        "(reserved for acreate/aupdate options)",
        "drift_notes.returning cannot be a model field "
        "(reserved for acreate/aupdate options)",
    ]


def test_an_unreadable_type_wins_over_a_reserved_name() -> None:
    schema = RawSchema("postgres")
    schema.tables["t"] = RawTable(
        "t",
        [RawColumn("id", "uuid", False), RawColumn("delete", "point", True)],
        ("id",),
    )
    live = build_live(schema)
    assert live.unsupported == {"t": {"delete": "point"}}
    assert live.names == {"t": {"delete": "collides with Model.delete"}}


@pytest.mark.parametrize(
    ("name", "model_problem", "source_problem"),
    [
        ("metadata", None, None),
        ("ünï", None, "not a plain ASCII name"),
        ("class", None, "a Python keyword"),
        ("objects", None, None),
        ("model_fields", None, None),
        ("delete", "collides with Model.delete", "collides with Model.delete"),
        ("__x", "reserved (dunder)", "not a plain ASCII name"),
        (
            "returning",
            "reserved for acreate/aupdate options",
            "reserved for acreate/aupdate options",
        ),
    ],
)
def test_the_model_rule_and_the_source_rule_split(
    name: str, model_problem: str | None, source_problem: str | None
) -> None:
    assert field_name_problem(name) == model_problem
    assert source_name_problem(name) == source_problem
    if model_problem is None:
        Model.check_names((name,))  # keywords and non-ASCII names stay accepted
    else:
        with pytest.raises(RegistrationError):
            Model.check_names((name,))
