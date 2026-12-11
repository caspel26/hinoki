"""Rendering blocks to HTML with one set of templates.

A ``Context`` carries what a render needs: the compiled templates, the
fragments built on them (with the timezone), who is rendering (for error
messages) and, for the admin, the renderers of its own blocks (forms and
action buttons) in ``extra``. Every value a block holds is escaped; ``Raw``
is not trusted in a cell. A ``ui.Component`` renders its checked template;
its slots hold only ``hinoki.ui`` blocks and components, never the owner's
own blocks.
"""

from __future__ import annotations

import dataclasses
import itertools
import types
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

from hinoki.ui.blocks import Details, Notice, Section, Stats, Table, Text
from hinoki.ui.charts import Chart, chart_html
from hinoki.ui.components import (
    MAX_DEPTH,
    Component,
    field_text,
    loaded,
    render_with,
    slot_blocks,
)
from hinoki.ui.fragments import Fragments, plain_text
from hinoki.ui.parts import SAFE_HREF, Avatar, Badge, Link
from hinoki.ui.templates import Raw, TemplateError, Templates, escape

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
        rendered = link_html(value)
    elif isinstance(value, Component):
        rendered = render_component(ctx, value)
    elif ctx.cell_hook is not None:
        rendered = ctx.cell_hook(ctx, value)
    if rendered is not None:
        return rendered
    return escape(
        plain_text(
            str(value) if isinstance(value, Raw) else value, ctx.fragments.timezone
        )
    )


def link_html(link: Link) -> Raw:
    """A link; an address that is not a same-site path or http(s) is shown as text."""
    if not SAFE_HREF.fullmatch(link.href):
        return escape(link.label)
    rel = "" if link.href.startswith("/") else ' rel="noopener noreferrer"'
    href, label = escape(link.href), escape(link.label)
    return Raw(f'<a class="hn-rowlink" href="{href}"{rel}>{label}</a>')


def render_table(ctx: Context, table: Table) -> Raw:
    if not table.rows:
        return ctx.templates.render("empty", message=table.empty)
    head = "".join(
        f'<th scope="col">{escape(name)}</th>'
        if name
        else '<th scope="col"><span class="hn-visually-hidden">Actions</span></th>'
        for name in table.columns
    )
    body = "".join(
        "<tr>" + "".join(f"<td>{cell(ctx, value)}</td>" for value in row) + "</tr>"
        for row in table.rows
    )
    return ctx.templates.render(
        "datatable",
        caption=table.caption or ctx.label,
        head=Raw(head),
        rows=Raw(body),
    )


def render_details(ctx: Context, block: Details) -> Raw:
    if not block.fields:
        return ctx.templates.render("empty", message=block.empty)
    pairs = "".join(
        f"<dt>{escape(label)}</dt><dd>{cell(ctx, value)}</dd>"
        for label, value in block.fields.items()
    )
    return Raw(f'<dl class="hn-details">{pairs}</dl>')


def render_section(ctx: Context, section: Section) -> Raw:
    inner = dataclasses.replace(ctx, label=section.title, nested=True)
    ident = f"hn-section-{next(ctx.ids)}"  # one counter per render: ids never repeat
    return ctx.fragments.panel(
        ident, section.title, render_blocks(inner, section.blocks)
    )


def render_text(_ctx: Context, block: Text) -> Raw:
    return Raw(f'<p class="hn-page-text">{escape(block.text)}</p>')


def render_notice(ctx: Context, block: Notice) -> Raw:
    return ctx.fragments.notice(block.kind, block.text)


def render_stats(ctx: Context, block: Stats) -> Raw:
    cards = Raw("".join(ctx.fragments.stat(each) for each in block.stats))
    return ctx.templates.render("stats", cards=cards)


def render_chart(_ctx: Context, block: Chart) -> Raw:
    return chart_html(block)


def render_link(_ctx: Context, block: Link) -> Raw:
    """A link as a block of its own, under the text it follows."""
    return Raw(f'<p class="hn-page-link">{link_html(block)}</p>')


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
    }
)


def render_component(ctx: Context, component: Component) -> Raw:
    """A component's template with its values escaped and its slots rendered
    one level deeper, without the owner's own blocks. A component that is not
    loaded yet is loaded now; a bad one is a ``TemplateError``."""
    spec = loaded(type(component))
    if ctx.depth >= MAX_DEPTH:
        raise TemplateError(
            f"{ctx.owner}: components are nested more than {MAX_DEPTH} levels deep"
        )
    inner = dataclasses.replace(ctx, depth=ctx.depth + 1, extra=EMPTY, cell_hook=None)
    timezone = ctx.fragments.timezone
    values: dict[str, str] = {}
    for field in spec.fields:
        value = getattr(component, field.name)
        values[field.name] = (
            render_blocks(inner, slot_blocks(spec, field, value))
            if field.slot
            else field_text(spec, field, value, timezone)
        )
    return render_with(spec, values)


def render_block(ctx: Context, block: object) -> Raw:
    """One block, looked up by its exact type, then in the owner's ``extra``,
    then as a ``ui.Component``."""
    render = RENDERERS.get(type(block)) or ctx.extra.get(type(block))
    if render is not None:
        return render(ctx, block)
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
]
