"""``ModelAdmin.blank`` and ``json_fields`` on the model forms, and the buttons
``ModelAdmin.buttons`` puts on a row's page."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from hinoki import Access, Caller, Hinoki
from hinoki.admin import ActionButton, Admin, ModelAdmin
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.orm import Model, field, use_database
from hinoki.schema import JsonValue
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

FORM = {"content-type": "application/x-www-form-urlencoded"}


class Widget(Model, table="af_widgets"):
    id: int = field(primary_key=True)
    name: str = field(max_length=40)
    extra: str = field(max_length=40)
    settings: dict[str, int] = field()
    tags: list[str] | None = None
    raw: JsonValue = None
    note: str | None = None


class WidgetAdmin(ModelAdmin[Widget]):
    slug = "widgets"
    columns = ("name",)
    blank = ("extra",)
    json_fields = ("settings", "tags", "raw")

    def buttons(self, principal: Caller[Any], row: Widget) -> Sequence[ActionButton]:
        return [ActionButton("Reset <it>", f"{self.site.base}/widgets-reset/{row.id}")]


@pytest.fixture
async def client(tmp_path: Path) -> AsyncIterator[ASGIClient]:
    url = f"sqlite://{tmp_path / 'fields.sqlite3'}"
    database = await Database.connect(url)
    await database.aexecute(
        "CREATE TABLE af_widgets (id integer PRIMARY KEY, name text NOT NULL, "
        "extra text NOT NULL, settings text NOT NULL, tags text, raw text, note text)"
    )
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Widget, WidgetAdmin, slug="widgets")
    app = Hinoki(include=[site], modules=[DatabaseModule(url)])
    try:
        with use_database(database):
            await Widget.acreate(id=1, name="one", extra="x", settings={"a": 1})
            async with ASGIClient(app) as opened:
                yield opened
    finally:
        database.close()


async def save(client: ASGIClient, **changes: str) -> Any:
    shown = await client.get("/admin/widgets/1")
    csrf = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
    assert csrf is not None
    data = {"name": "one", "extra": "x", "settings": '{"a": 1}', "tags": "", "raw": ""}
    return await client.post(
        "/admin/widgets/1",
        body=urlencode({**data, **changes, "csrf": csrf[1]}).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf[1]}"},
    )


async def test_a_blank_field_saves_empty_text(client: ASGIClient) -> None:
    reply = await save(client, extra="")

    assert reply.status == 303
    assert (await Widget.aget(id=1)).extra == ""


async def test_a_required_field_not_listed_as_blank_refuses_empty(
    client: ASGIClient,
) -> None:
    reply = await save(client, name="")

    assert reply.status == 422
    assert (await Widget.aget(id=1)).name == "one"


async def test_json_fields_are_edited_as_text(client: ASGIClient) -> None:
    shown = (await client.get("/admin/widgets/1")).raw.decode()
    reply = await save(client, settings='{"a": 2, "b": 3}', tags='["x"]', raw='"text"')

    assert "<textarea" in shown and "&quot;a&quot;: 1" in shown
    assert reply.status == 303
    saved = await Widget.aget(id=1)
    assert (saved.settings, saved.tags, saved.raw) == ({"a": 2, "b": 3}, ["x"], "text")


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        ("settings", "{", "enter valid JSON"),
        ("settings", "[1]", "enter a JSON object"),
        ("tags", '{"a": 1}', "enter a JSON array"),
        ("settings", "[" * 5000, "enter valid JSON"),
        ("raw", "NaN", "enter valid JSON"),
    ],
)
async def test_json_that_does_not_fit_is_refused(
    client: ASGIClient, name: str, text: str, message: str
) -> None:
    reply = await save(client, **{name: text})

    assert reply.status == 422
    assert message in reply.raw.decode()
    assert (await Widget.aget(id=1)).settings == {"a": 1}


async def test_the_row_page_shows_its_buttons(client: ASGIClient) -> None:
    edit = (await client.get("/admin/widgets/1")).raw.decode()
    add = (await client.get("/admin/widgets/add")).raw.decode()

    assert 'action="/admin/widgets-reset/1"' in edit
    assert "Reset &lt;it&gt;" in edit
    assert "widgets-reset" not in add


@pytest.mark.parametrize(
    ("option", "columns", "message"),
    [
        ("blank", ("note",), "blank"),
        ("blank", ("id",), "blank"),
        ("blank", ("missing",), "blank"),
        ("json_fields", ("name",), "json_fields"),
        ("json_fields", ("missing",), "json_fields"),
    ],
)
def test_an_option_that_does_not_fit_the_column_is_refused(
    option: str, columns: tuple[str, ...], message: str
) -> None:
    admin_class = type("Bad", (ModelAdmin,), {"model": Widget, option: columns})
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    with pytest.raises(RegistrationError, match=message):
        site.register(Widget, admin_class)
