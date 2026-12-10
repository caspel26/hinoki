"""Page components are plain functions whose blocks type-check in Page and Section."""

from collections.abc import Sequence
from typing import assert_type
from uuid import UUID, uuid4

from hinoki import admin
from hinoki.orm import Model, field


class TypedPost(Model):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str


def results(
    columns: Sequence[str], rows: Sequence[Sequence[object]], *, empty: str
) -> admin.Section:
    return admin.Section("Matches", admin.Table(columns, rows, empty=empty))


def record(title: str, fields: Sequence[tuple[str, object]]) -> admin.Section:
    return admin.Section(title, admin.Details(dict(fields)))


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


async def publish(action: admin.ActionRequest[None], post_id: UUID) -> admin.Redirect:
    post = await action.row(TypedPost, post_id, "change")
    assert_type(post, TypedPost)
    return admin.Redirect(to=action.admin_url("posts"))


async def scoped(page: admin.PageRequest[None]) -> None:
    assert_type(await page.row(TypedPost, uuid4()), TypedPost)
    assert_type(await page.rows(TypedPost), list[TypedPost])
    assert_type(
        await page.rows(TypedPost, lambda q: q.filter(title="x").limit(5)),
        list[TypedPost],
    )
    assert_type(page.button("Publish", publish, post_id=uuid4()), admin.ActionButton)
    page.button("Publish", publish, post_id=1.5)  # type: ignore[arg-type]


assert_type(actions([], "n"), tuple[admin.Block, ...])
admin.Page(
    results(("Title",), [["Hello"]], empty="None."),
    record("Post", [("Title", "Hello")]),
    *actions([], "n"),
)
admin.Page(
    admin.Section("Post", admin.Details({"A": 1, "B": admin.Avatar("x")})),
    admin.Details({}),
)
admin.Section("t", admin.Text("x"), *summary("n", [["Hello", "Draft"]]))
admin.Page(*not_blocks())  # type: ignore[arg-type]
