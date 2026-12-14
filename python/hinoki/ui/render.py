"""Rendering blocks to HTML with one set of templates.

A ``Context`` carries what a render needs: the compiled templates, the
fragments built on them (with the timezone), who is rendering (for error
messages) and, for the admin, the renderers of its own blocks (forms and
action buttons) in ``extra``. Every value a block holds is escaped; ``Raw``
is not trusted in a cell. A ``ui.Component`` renders its checked template;
its slots hold only ``hinoki.ui`` blocks and components, never the owner's
own blocks. A ``ui.use`` block renders the component its renderer resolves,
with its block values rendered the same way.
"""

from __future__ import annotations

import dataclasses
import itertools
import re
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, cast

from hinoki import core
from hinoki.ui.blocks import Block, Details, Notice, Section, Stats, Table, Text
from hinoki.ui.charts import Chart, chart_html
from hinoki.ui.components import (
    MAX_DEPTH,
    Component,
    FieldSpec,
    Loaded,
    check_page_fields,
    field_specs,
    field_text,
    loaded,
    prepare_class,
    render_with,
    schema_field_specs,
    slot_blocks,
)
from hinoki.ui.contexts import SHAPES, Detail, Html
from hinoki.ui.fragments import Fragments, plain_text
from hinoki.ui.parts import SAFE_HREF, Avatar, Badge, Link
from hinoki.ui.templates import Placed, Raw, TemplateError, Templates, escape
from hinoki.ui.uses import Use

type BlockRenderer = Callable[[Context, Any], Raw]
type CellHook = Callable[[Context, object], Raw | None]

EMPTY: Mapping[type, BlockRenderer] = types.MappingProxyType({})


@dataclasses.dataclass(frozen=True, slots=True)
class Context:
    """What one render needs. ``label`` is the default table caption (the title
    of the section or page); ``nested`` is true inside a section; ``ids``
    numbers the sections of one render so their ids never repeat; ``depth``
    counts the components a block is nested in."""

    templates: Templates
    fragments: Fragments
    owner: str  # "admin page /x": who renders, for error messages
    label: str = ""
    nested: bool = False
    ids: Iterator[int] = dataclasses.field(default_factory=itertools.count)
    extra: Mapping[type, BlockRenderer] = EMPTY  # the admin's own blocks
    cell_hook: CellHook | None = None  # a cell value only the owner renders
    depth: int = 0


def cell(ctx: Context, value: object) -> Raw:
    """A table cell or a detail value. ``Raw`` is not special: it is escaped
    like any text."""
    rendered: Raw | None = None
    if isinstance(value, Badge):
        rendered = ctx.fragments.badge(value)
    elif isinstance(value, Avatar):
        rendered = ctx.fragments.avatar(value.name)
    elif isinstance(value, Link):
        rendered = link_html(ctx.templates, value)
    elif isinstance(value, Component):
        rendered = render_component(ctx, value)
    elif isinstance(value, Use):
        rendered = render_use(ctx, value)
    elif ctx.cell_hook is not None:
        rendered = ctx.cell_hook(ctx, value)
    if rendered is not None:
        return rendered
    return escape(
        plain_text(
            str(value) if isinstance(value, Raw) else value, ctx.fragments.timezone
        )
    )


OPEN_TAG = re.compile(r"^<([A-Za-z][A-Za-z0-9-]*)([^>]*?)(/?)>")
CLASS_ATTR = re.compile(r'(\sclass=")([^"]*)(")')


def apply_html_attrs(html: Raw, css_class: str, attrs: Mapping[str, str]) -> Raw:
    """Merge ``css_class`` and escaped ``attrs`` into the root opening tag of
    ``html``; user ``attrs`` override any matching default attribute on the
    root element. Returns ``html`` unchanged when both are empty."""
    if not css_class and not attrs:
        return html
    match = OPEN_TAG.match(html)
    if match is None:
        return html
    tag, inside, close = match.group(1), match.group(2), match.group(3)
    if css_class:
        if CLASS_ATTR.search(inside):
            inside = CLASS_ATTR.sub(rf"\g<1>\g<2> {css_class}\g<3>", inside, count=1)
        else:
            inside = f'{inside} class="{css_class}"'
    for key, value in attrs.items():
        escaped = escape(value)
        attr_re = re.compile(rf'(\s{re.escape(key)}=")[^"]*(")')
        if attr_re.search(inside):
            inside = attr_re.sub(
                lambda m, val=escaped: f"{m.group(1)}{val}{m.group(2)}",
                inside,
                count=1,
            )
        else:
            inside = f'{inside} {key}="{escaped}"'
    return Raw(f"<{tag}{inside}{close}>{html[match.end() :]}")


def link_html(templates: Templates, link: Link) -> Raw:
    """A link; an address that is not a same-site path, http(s), mailto or
    tel is shown as text."""
    if not SAFE_HREF.fullmatch(link.href):
        return escape(link.label)
    external = link.href.startswith(("http://", "https://"))
    rendered = templates.component(
        "RowLink", href=link.href, label=link.label, external=external
    )
    return apply_html_attrs(rendered, link.css_class, link.attrs)


def render_table(ctx: Context, table: Table) -> Raw:
    if not table.rows:
        return ctx.templates.render("empty", message=table.empty)
    t = ctx.templates
    rows = tuple(tuple(cell(ctx, value) for value in row) for row in table.rows)
    return t.render(
        "datatable",
        caption=table.caption or ctx.label,
        head=t.component("TableHead", columns=tuple(table.columns)),
        rows=t.component("TableRows", rows=rows),
    )


def render_details(ctx: Context, block: Details) -> Raw:
    if not block.fields:
        return ctx.templates.render("empty", message=block.empty)
    fields = tuple(
        Detail(label=label, value=cast(Html, cell(ctx, value)))
        for label, value in block.fields.items()
    )
    return ctx.templates.component("Details", fields=fields)


def render_section(ctx: Context, section: Section) -> Raw:
    inner = dataclasses.replace(ctx, label=section.title, nested=True)
    ident = f"hn-section-{next(ctx.ids)}"  # one counter per render: ids never repeat
    return ctx.fragments.panel(
        ident, section.title, render_blocks(inner, section.blocks)
    )


def render_text(ctx: Context, block: Text) -> Raw:
    return ctx.templates.component("PageText", text=block.text)


def render_notice(ctx: Context, block: Notice) -> Raw:
    return ctx.fragments.notice(block.kind, block.text)


def render_stats(ctx: Context, block: Stats) -> Raw:
    cards = Raw("".join(ctx.fragments.stat(each) for each in block.stats))
    return ctx.templates.render("stats", cards=cards)


def render_chart(_ctx: Context, block: Chart) -> Raw:
    return chart_html(block)


def render_link(ctx: Context, block: Link) -> Raw:
    """A link as a block of its own, under the text it follows."""
    return ctx.templates.component("PageLink", link=link_html(ctx.templates, block))


def check_depth(ctx: Context) -> None:
    """Deeper than ``MAX_DEPTH`` components is a ``TemplateError``."""
    if ctx.depth >= MAX_DEPTH:
        raise TemplateError(
            f"{ctx.owner}: components are nested more than {MAX_DEPTH} levels deep"
        )


def nested(ctx: Context) -> Context:
    """The context of the blocks a component holds: one level deeper, without
    the owner's own blocks; deeper than ``MAX_DEPTH`` is a ``TemplateError``."""
    check_depth(ctx)
    return dataclasses.replace(ctx, depth=ctx.depth + 1, extra=EMPTY, cell_hook=None)


def is_blocks(value: object) -> bool:
    return isinstance(value, tuple | list) and all(
        isinstance(each, Block) for each in value
    )


def use_value(ctx: Context, name: str, value: object) -> object:
    """A ``ui.use`` value as the template reads it: blocks (and ``children``)
    rendered to html, a ``str`` subclass such as ``Raw`` as plain text, and
    anything else as given."""
    if isinstance(value, Block):
        return Placed(render_blocks(ctx, (value,)))
    if is_blocks(value) and (value or name == "children"):
        return Placed(render_blocks(ctx, cast(Sequence[Block], value)))
    if isinstance(value, str) and type(value) is not str:
        return str.__str__(value)
    return value


def render_use(ctx: Context, use: Use) -> Raw:
    """The component ``use`` names, resolved by this renderer; a problem with
    its values is a ``TemplateError`` naming the renderer and its theme."""
    inner = nested(ctx)
    values = {name: use_value(inner, name, value) for name, value in use.values.items()}
    try:
        return ctx.templates.use(use.name, values, ctx.fragments.timezone)
    except TemplateError as exc:
        raise TemplateError(
            f"ui.use({use.name!r}) placed by {ctx.owner} "
            f"(theme {ctx.templates.theme.name}): {exc}",
            problems=exc.problems,
            truncated=exc.truncated,
        ) from None


RENDERERS: Mapping[type, BlockRenderer] = types.MappingProxyType(
    {
        Section: render_section,
        Text: render_text,
        Notice: render_notice,
        Table: render_table,
        Details: render_details,
        Stats: render_stats,
        Chart: render_chart,
        Link: render_link,
        Use: render_use,
    }
)


def page_value(ctx: Context, spec: Loaded, field: FieldSpec, value: object) -> object:
    """A field value as a page template reads it: a slot rendered with the
    nested context, a value checked and passed as it is."""
    if field.slot:
        return Placed(render_blocks(nested(ctx), slot_blocks(spec, field, value)))
    if field.types:
        field_text(spec, field, value, ctx.fragments.timezone)
    return str.__str__(value) if isinstance(value, str) else value


def text_value(ctx: Context, spec: Loaded, field: FieldSpec, value: object) -> str:
    """A field value as a component's own template reads it: text."""
    if field.slot:
        return render_blocks(nested(ctx), slot_blocks(spec, field, value))
    return field_text(spec, field, value, ctx.fragments.timezone)


def class_template(templates: Templates, cls: type[Component]) -> Loaded:
    """Resolve the default file through the renderer that places the class."""
    if not templates.directories or cls.__name__ in SHAPES:
        return loaded(cls)
    prepared = templates.prepare()
    name = cls.__name__
    params = prepared.params.get(name)
    if params is None:
        return loaded(cls)
    kind = prepare_class(cls)
    fields = schema_field_specs(cls) if kind == "schema" else field_specs(cls)
    check_page_fields(params, fields)
    return Loaded(name, prepared.page, fields)


def render_component(ctx: Context, component: Component) -> Raw:
    """Render a class component with its values and rendered child blocks."""
    spec = class_template(ctx.templates, type(component))
    check_depth(ctx)  # the nested context itself is built only for a slot
    value = page_value if isinstance(spec.template, core.PageTemplate) else text_value
    values = {
        field.name: value(ctx, spec, field, getattr(component, field.name))
        for field in spec.fields
    }
    return render_with(spec, values, ctx.fragments.timezone)


def render_block(ctx: Context, block: object) -> Raw:
    """One block, looked up by its exact type, then in the owner's ``extra``,
    then as a ``ui.Component``."""
    render = RENDERERS.get(type(block)) or ctx.extra.get(type(block))
    if render is not None:
        rendered = render(ctx, block)
        if not isinstance(block, Link):
            css_class = getattr(block, "css_class", "")
            attrs = getattr(block, "attrs", None)
            if css_class or attrs:
                return apply_html_attrs(rendered, css_class, attrs or {})
        return rendered
    if isinstance(block, Component):
        return render_component(ctx, block)
    raise TypeError(f"{ctx.owner}: {type(block).__name__} is not a block")


def render_blocks(ctx: Context, blocks: Sequence[object]) -> Raw:
    return Raw("".join(render_block(ctx, block) for block in blocks))


__all__ = [
    "RENDERERS",
    "Context",
    "cell",
    "link_html",
    "render_block",
    "render_blocks",
    "render_component",
    "render_use",
]
