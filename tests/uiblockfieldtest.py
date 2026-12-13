"""The block field kind of ``ui.Component``: ``ui.Block``, ``ui.Children`` and
sequences or unions of blocks, checked when the component is built, and
refused wherever a value would be read from or written to JSON."""

from __future__ import annotations

import datetime
from collections.abc import Sequence

import pytest

from hinoki import Hinoki, Schema, http, ui
from hinoki.ai.mcpapp import select
from hinoki.errors import Conflict, RegistrationError, ValidationError
from hinoki.openapi import OpenAPIBuilder
from hinoki.ui.fragments import Fragments
from hinoki.ui.render import Context, render_blocks
from hinoki.ui.templates import Templates


class Card(ui.Component):
    template = "<article><h3>{{ title }}</h3>{{{ body }}}{{{ children }}}</article>"
    title: str
    body: ui.Block | None = None
    children: ui.Children = ()


class Stack(ui.Component):
    template = "<div>{{{ items }}}</div>"
    items: Sequence[ui.Block] = ()


class Either(ui.Component):
    template = "<div>{{{ content }}}</div>"
    content: ui.Block | tuple[ui.Block, ...]


class Holder(Schema):
    card: Card


def render(*blocks: object) -> str:
    templates = Templates()
    ctx = Context(
        templates=templates,
        fragments=Fragments(templates, datetime.UTC),
        owner="test",
    )
    return str(render_blocks(ctx, blocks))


def test_children_and_sequences_are_normalized_to_tuples() -> None:
    text = ui.Text("a")
    assert Card(title="T", children=[text]).children == (text,)
    assert Card(title="T", children=text).children == (text,)  # type: ignore[arg-type]
    assert Stack(items=[text, text]).items == (text, text)
    assert Either(content=[text]).content == (text,)  # type: ignore[arg-type]
    assert Either(content=text).content is text


def test_a_component_with_block_fields_renders() -> None:
    found = render(
        Card(
            title="T",
            body=ui.Text("body"),
            children=[Stack(items=[ui.Text("one")])],
        )
    )
    assert found == (
        '<article><h3>T</h3><p class="hn-page-text">body</p>'
        '<div><p class="hn-page-text">one</p></div></article>'
    )


def test_a_subclass_normalizes_inherited_and_own_block_fields() -> None:
    class Wide(Stack):
        template = "<div>{{{ items }}}{{{ extra }}}</div>"
        extra: ui.Children = ()

    text = ui.Text("a")
    wide = Wide(items=[text], extra=text)  # type: ignore[arg-type]
    assert (wide.items, wide.extra) == ((text,), (text,))
    with pytest.raises(ValidationError) as found:
        Wide(items=["a"])  # type: ignore[list-item]
    assert [detail.path for detail in found.value.details] == ["items"]


@pytest.mark.parametrize(
    ("build", "path"),
    [
        (lambda: Card(title="T", body="text"), "body"),  # type: ignore[arg-type]
        (lambda: Card(title="T", children=["text"]), "children"),  # type: ignore[list-item]
        (lambda: Stack(items=[ui.Text("a"), 3]), "items"),  # type: ignore[list-item]
        (lambda: Either(content={"a": 1}), "content"),  # type: ignore[arg-type]
    ],
)
def test_a_value_that_is_not_a_block_is_a_validation_error(
    build: object, path: str
) -> None:
    with pytest.raises(ValidationError) as found:
        build()  # type: ignore[operator]
    assert [detail.path for detail in found.value.details] == [path]
    assert found.value.details[0].code == "type"


def test_block_fields_check_the_types_declared_by_the_component() -> None:
    class TypedCard(ui.Component):
        body: ui.Text
        links: tuple[ui.Link, ...] | tuple[ui.Text, ...]

    text = ui.Text("one")
    link = ui.Link("Read", "/one")
    assert TypedCard(body=text, links=[link]).links == (link,)  # type: ignore[arg-type]
    with pytest.raises(ValidationError) as found:
        TypedCard(body=link, links=(link, text))  # type: ignore[arg-type]
    assert [detail.path for detail in found.value.details] == ["body", "links"]


def test_a_component_with_block_fields_cannot_be_read_from_json() -> None:
    with pytest.raises(TypeError) as found:
        Card.validate({"title": "T"})
    assert str(found.value) == (
        "Card holds ui.Block fields (body, children); build it in Python, it "
        "cannot be read from JSON"
    )
    with pytest.raises(TypeError, match="cannot be read from JSON"):
        Card.validate_json(b'{"title": "T"}')
    assert Card(title="T").title == "T"


def test_a_component_without_block_fields_still_reads_json() -> None:
    class Plain(ui.Component):
        template = "<i>{{ x }}</i>"
        x: str

    assert Plain.validate({"x": "a"}) == Plain(x="a")


def test_a_route_returning_a_component_is_refused_at_registration() -> None:
    @http.get("/card")
    async def card() -> Card:
        return Card(title="T")

    with pytest.raises(RegistrationError) as found:
        Hinoki(include=[card])
    assert str(found.value).endswith(
        ".card: Card is a ui.Component (it holds ui.Block fields); return it "
        "inside a ui.Page with a ui.PageRenderer, not as JSON"
    )


def test_a_schema_holding_a_component_is_refused_in_a_response() -> None:
    @http.get("/held")
    async def held() -> list[Holder]:
        return []

    with pytest.raises(
        RegistrationError, match=r"\.held: Holder holds ui\.Block fields \(card\)"
    ):
        Hinoki(include=[held])


def test_a_component_is_refused_as_a_request_body() -> None:
    @http.post("/card")
    async def post_card(card: Card) -> dict[str, str]:
        return {"title": card.title}

    with pytest.raises(
        RegistrationError, match=r"\.post_card: Card is a ui\.Component"
    ):
        Hinoki(include=[post_card])


def test_a_plain_schema_with_a_block_field_is_python_only() -> None:
    class Panel(Schema):
        body: ui.Block

    assert Panel(body=ui.Text("x")).body == ui.Text("x")
    with pytest.raises(TypeError, match=r"Panel holds ui\.Block fields"):
        Panel.validate({"body": {}})


@pytest.mark.parametrize(("schema", "field"), [(Card, "body"), (Holder, "card")])
def test_openapi_refuses_python_only_schema(schema: type[Schema], field: str) -> None:
    builder = OpenAPIBuilder(Hinoki(), "UI", "1")
    with pytest.raises(
        RegistrationError, match=rf"{schema.__name__}.*{field}.*JSON Schema"
    ):
        builder.object_schema(schema)


def test_mcp_refuses_python_only_error_details() -> None:
    class BlockConflict(Conflict):
        code = "block_conflict"
        details_schema = Holder

    @http.get("/blocked", errors=(BlockConflict,))
    async def blocked() -> None: ...

    app = Hinoki(include=[blocked])
    with pytest.raises(RegistrationError, match=r"Holder.*card.*JSON Schema"):
        select(app, ["*.blocked"], allow_writes=False, mount="/mcp")
