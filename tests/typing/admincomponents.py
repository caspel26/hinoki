"""Page components are plain functions whose blocks type-check in Page and Section."""

from collections.abc import Sequence
from typing import assert_type

from hinoki import admin


def results(
    columns: Sequence[str], rows: Sequence[Sequence[object]], *, empty: str
) -> admin.Section:
    return admin.Section("Matches", admin.Table(columns, rows, empty=empty))


def record(title: str, fields: Sequence[tuple[str, object]]) -> admin.Section:
    return admin.Section(title, admin.Table(("Field", "Value"), fields))


def actions(
    buttons: Sequence[admin.ActionButton], note: str
) -> tuple[admin.Block, ...]:
    if not buttons:
        return ()
    return (admin.Section("Actions", *buttons), admin.Text(note))


def summary(note: str, rows: Sequence[Sequence[object]]) -> tuple[admin.Block, ...]:
    return (admin.Text(note), admin.Table(("Title", "State"), rows))


def not_blocks() -> tuple[str, ...]:
    return ("plain text",)


assert_type(actions([], "n"), tuple[admin.Block, ...])
admin.Page(
    results(("Title",), [["Hello"]], empty="None."),
    record("Post", [("Title", "Hello")]),
    *actions([], "n"),
)
admin.Section("t", admin.Text("x"), *summary("n", [["Hello", "Draft"]]))
admin.Page(*not_blocks())  # type: ignore[arg-type]
