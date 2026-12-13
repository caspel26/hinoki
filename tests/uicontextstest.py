"""The built-in components and their published contexts (contract 1).

Each built-in template is a component file ``assets/components/<Name>.html`` in
the page syntax, and ``hinoki.ui.contexts`` publishes the names it reads and
their kind (text, html block or flag). The legacy templates these components
replace (``tests/fixtures/legacy-components``, today's files) render the same
bytes from the same values, so nothing a page shows changes."""

from __future__ import annotations

import datetime
import logging
from pathlib import Path

import pytest

from hinoki import core
from hinoki.ui import contexts
from hinoki.ui.templates import ASSETS, Raw, TemplateError, Templates, placeholders

LEGACY = Path(__file__).parent / "fixtures" / "legacy-components"
BUILT_IN = ASSETS / "components"
HOSTILE = "<b \"q\" 'a' & x>"


def built_in() -> core.PageTemplate:
    files = [
        (path.stem, f"components/{path.name}", path.read_text(encoding="utf-8"))
        for path in sorted(BUILT_IN.glob("*.html"))
    ]
    return core.PageTemplate([("built-in", "override", files)])


def test_every_built_in_component_file_has_a_published_context() -> None:
    files = {path.stem for path in BUILT_IN.glob("*.html")}
    assert files == set(contexts.SHAPES)
    assert contexts.CONTRACT == 1


LEGACY_SHAPES = sorted(name for name, shape in contexts.SHAPES.items() if shape.legacy)


def test_every_legacy_name_maps_to_a_component() -> None:
    legacy = {path.stem for path in LEGACY.glob("*.html")}
    assert set(contexts.LEGACY) == legacy
    assert {contexts.LEGACY[name] for name in legacy} == set(LEGACY_SHAPES)
    for name, component in contexts.LEGACY.items():
        assert contexts.SHAPES[component].legacy == name


@pytest.mark.parametrize("component", sorted(contexts.SHAPES))
def test_a_built_in_component_reads_exactly_its_context(component: str) -> None:
    shape = contexts.SHAPES[component]
    parameters = dict(built_in().parameters(component))
    assert set(parameters) == set(shape.names) - set(shape.theme_only)
    # Every name of a legacy component is required, except a flag, which is
    # only tested.
    optional = {name for name, required in parameters.items() if not required}
    if shape.legacy:
        assert optional == {flag.name for flag in shape.flags}


@pytest.mark.parametrize("name", sorted(contexts.LEGACY))
def test_the_legacy_names_keep_the_placeholders_of_today(name: str) -> None:
    source = (LEGACY / f"{name}.html").read_text(encoding="utf-8")
    assert contexts.legacy_placeholders(name) == placeholders(source)


def test_the_four_in_tag_blocks_became_flags() -> None:
    flags = {
        (component, flag.name, flag.legacy)
        for component, shape in contexts.SHAPES.items()
        for flag in shape.flags
    }
    assert flags == {
        ("AdminNavItem", "is_current", "current"),
        ("AdminTab", "is_current", "current"),
        ("AdminFieldset", "is_open", "open"),
        ("AdminForm", "multipart", "enctype"),
    }


def values(
    shape: contexts.Shape, *, on: bool
) -> tuple[dict[str, object], dict[str, object]]:
    """The same synthetic values for the component and its legacy template."""
    new: dict[str, object] = {
        name: HOSTILE + name for name in shape.text if name not in shape.theme_only
    }
    new.update(
        {
            name: Raw(f"<i>{name}</i>")
            for name in shape.blocks
            if name not in shape.theme_only
        }
    )
    old = dict(new)
    if shape.name == "UiDocument":
        old["title"] = f"{new['title']} · {old.pop('site')}"
    if shape.name == "AdminPage":
        old["script"] = "/admin.js"
        new["scripts"] = Raw('<script src="/admin.js"></script>\n')
    for flag in shape.flags:
        new[flag.name] = on
        old[flag.legacy] = Raw(flag.markup if on else "")
    return new, old


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize("component", LEGACY_SHAPES)
def test_a_built_in_component_renders_the_bytes_of_its_legacy_template(
    component: str, on: bool
) -> None:
    if component == "AdminAuth":
        return  # the sign-in page's keyboard markup is checked in its own snapshots
    shape = contexts.SHAPES[component]
    legacy = (LEGACY / f"{shape.legacy}.html").read_text(encoding="utf-8")
    new, old = values(shape, on=on)
    rendered, replaced = built_in().render(component, new, Raw, datetime.UTC)
    assert replaced == []
    assert rendered == core.AdminTemplate(legacy).render(old, Raw)


# -- Templates: the built-ins through PageTemplate, legacy overrides as before --


def test_document_places_head_and_footer_around_the_page() -> None:
    rendered = Templates().component(
        "Document",
        lang="it",
        theme="studio",
        title="Orders <new>",
        stylesheet="/site.css",
        scripts=Raw('<script src="/site.js" defer></script>'),
        sprite=Raw(""),
        head=Raw('<link rel="stylesheet" href="/extra.css">'),
        children=Raw('<main id="main">Orders</main>'),
        footer=Raw("<footer>Support</footer>"),
    )
    assert '<html lang="it" data-theme="studio">' in rendered
    assert "<title>Orders &lt;new&gt;</title>" in rendered
    assert '<link rel="stylesheet" href="/extra.css"><script' in rendered
    assert '<main id="main">Orders</main><footer>Support</footer>' in rendered


def test_admin_document_places_a_script_block_supplied_by_the_runtime() -> None:
    rendered = Templates().component(
        "AdminPage",
        theme="studio",
        title="Orders",
        site="Ledger",
        stylesheet="/site.css",
        scripts=Raw('<script src="/admin.js"></script>\n'),
        sprite=Raw(""),
        shell=Raw('<main id="main">Orders</main>'),
    )
    assert "<title>Orders · Ledger</title>" in rendered
    assert '<script src="/admin.js"></script>\n</head>' in rendered
    assert 'href="#main">Skip to content</a>' in rendered


def test_a_text_value_is_escaped_even_when_it_is_raw_html() -> None:
    rendered = Templates().render("empty", message=Raw("<b>x</b>"))
    assert rendered == '<p class="hn-empty">&lt;b&gt;x&lt;/b&gt;</p>\n'


def test_a_text_value_is_shown_as_python_shows_it() -> None:
    rendered = Templates().render("empty", message=True)
    assert rendered == '<p class="hn-empty">True</p>\n'


def test_an_html_value_must_be_raw() -> None:
    with pytest.raises(TemplateError, match="'items' is raw but not a Raw value"):
        Templates().render("cards", items="<li>x</li>")


def test_a_missing_value_names_the_component_and_the_value() -> None:
    with pytest.raises(TemplateError, match="empty: no value for 'message'"):
        Templates().render("empty")


def test_an_unknown_component_is_refused() -> None:
    with pytest.raises(TemplateError, match="unknown component 'tabel'"):
        Templates().render("tabel")


def test_the_built_in_flags_take_the_legacy_markup_values() -> None:
    current = Templates().render(
        "tab", href="/a", current=Raw(' aria-current="page"'), label="A"
    )
    plain = Templates().render("tab", href="/a", current=Raw(""), label="A")
    assert current == '<a class="hn-tab" href="/a" aria-current="page">A</a>\n'
    assert plain == '<a class="hn-tab" href="/a">A</a>\n'


def test_a_legacy_override_renders_in_the_legacy_syntax(tmp_path: Path) -> None:
    (tmp_path / "components").mkdir()
    (tmp_path / "components" / "tab.html").write_text(
        '<a class="mine" href="{{ href }}"{{{ current }}}>{{ label }}</a>',
        encoding="utf-8",
    )
    rendered = Templates(tmp_path).render(
        "tab", href="/a", current=Raw(' aria-current="page"'), label="A"
    )
    assert rendered == '<a class="mine" href="/a" aria-current="page">A</a>'


def test_the_built_in_components_are_read_when_the_templates_are_prepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("a file was read")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", refuse)
        patched.setattr(Path, "read_bytes", refuse)
        templates = Templates(theme="paper")
    templates.prepare()
    assert templates.stylesheet().startswith(b"")
    assert "i-search" in templates.sprite


def test_an_unsafe_address_is_replaced_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="hinoki.ui"):
        rendered = Templates().render(
            "tab", href="javascript:alert(1)", current=Raw(""), label="A"
        )
    assert rendered == '<a class="hn-tab" href="about:invalid">A</a>\n'
    assert "AdminTab.href: an unsafe URL was replaced by about:invalid" in caplog.text


# -- markup the admin built in Python, now components with no legacy name -------

SEP = '<span class="hn-crumb-sep" aria-hidden="true">/</span>'


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([{"label": "Home <1>", "href": "/a"}], "<strong>Home &lt;1&gt;</strong>"),
        (
            [{"label": "W", "href": "/a"}, {"label": "N", "href": ""}],
            f'<a href="/a">W</a>{SEP}<strong>N</strong>',
        ),
        (
            [
                {"label": "W", "href": ""},
                {"label": "M", "href": "/m?x=1&y=2"},
                {"label": "N", "href": "/n"},
            ],
            f'W{SEP}<a href="/m?x=1&amp;y=2">M</a>{SEP}<strong>N</strong>',
        ),
    ],
)
def test_the_crumbs_link_every_item_but_the_last(
    items: list[dict[str, str]], expected: str
) -> None:
    assert Templates().component("AdminCrumbs", items=items) == expected


def test_the_frame_pieces_render_the_markup_the_admin_built() -> None:
    templates = Templates()
    assert templates.component("AdminThemeToggle") == (
        '<button type="button" class="hn-iconbtn" data-hn-theme-toggle '
        'aria-label="Switch light and dark colour scheme" aria-pressed="false">'
        '<svg class="hn-icon" aria-hidden="true"><use href="#i-sun"/></svg></button>'
    )
    assert templates.component("AdminUserAvatar", initials="A&") == (
        '<span class="hn-avatar" aria-hidden="true">A&amp;</span>'
    )
    assert templates.component("AdminNavGroup", label="<Shop>") == (
        '<p class="hn-nav-group">&lt;Shop&gt;</p>'
    )


def test_a_built_in_component_file_ends_with_a_newline() -> None:
    for name in contexts.SHAPES:
        source = (BUILT_IN / f"{name}.html").read_text(encoding="utf-8")
        assert source.endswith("\n"), name


CHANGE_LINK = (
    '<a class="hn-iconbtn" href="/a/password" aria-label="Change password">'
    '<svg class="hn-icon" aria-hidden="true"><use href="#i-settings"/></svg></a>'
)
SIGN_OUT = (
    '<form method="post" action="/a/logout">'
    '<input type="hidden" name="csrf" value="t&amp;1">'
    '<button class="hn-iconbtn" type="submit" aria-label="Sign out">'
    '<svg class="hn-icon" aria-hidden="true"><use href="#i-log-out"/></svg>'
    "</button></form>"
)
LEAVE = (
    '<a class="hn-iconbtn" href="/bye" aria-label="Sign out">'
    '<svg class="hn-icon" aria-hidden="true"><use href="#i-log-out"/></svg></a>'
)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {"password": "/a/password", "logout": "/a/logout", "logout_url": ""},
            CHANGE_LINK + SIGN_OUT,
        ),
        ({"password": "", "logout": "", "logout_url": "/bye"}, LEAVE),
        ({"password": "", "logout": "", "logout_url": ""}, ""),
    ],
)
def test_the_user_actions_render_the_markup_the_admin_built(
    values: dict[str, str], expected: str
) -> None:
    rendered = Templates().component("AdminUserActions", csrf="t&1", **values)
    assert rendered == expected


# -- 8.2: tables, details, links and stats --------------------------------------


def test_a_table_head_hides_the_label_of_an_unnamed_column() -> None:
    assert Templates().component("TableHead", columns=("A<", "")) == (
        '<th scope="col">A&lt;</th>'
        '<th scope="col"><span class="hn-visually-hidden">Actions</span></th>'
    )


def test_table_rows_place_their_cells_as_html() -> None:
    rows = ((Raw("<b>1</b>"), Raw("x")), (Raw("2"), Raw("")))
    assert Templates().component("TableRows", rows=rows) == (
        "<tr><td><b>1</b></td><td>x</td></tr><tr><td>2</td><td></td></tr>"
    )


def test_details_pair_each_label_with_its_html_value() -> None:
    fields = ({"label": "A&", "value": Raw("<i>1</i>")},)
    assert Templates().component("Details", fields=fields) == (
        '<dl class="hn-details"><dt>A&amp;</dt><dd><i>1</i></dd></dl>'
    )


def test_links_text_and_stat_links_render_the_markup_ui_built() -> None:
    templates = Templates()
    own = templates.component("RowLink", href="/a?b=1&c", label="L<", external=False)
    away = templates.component(
        "RowLink", href="https://x.example", label="X", external=True
    )
    assert own == '<a class="hn-rowlink" href="/a?b=1&amp;c">L&lt;</a>'
    assert away == (
        '<a class="hn-rowlink" href="https://x.example" rel="noopener noreferrer">X</a>'
    )
    assert templates.component("PageLink", link=Raw("<a>x</a>")) == (
        '<p class="hn-page-link"><a>x</a></p>'
    )
    assert templates.component("PageText", text="a<b") == (
        '<p class="hn-page-text">a&lt;b</p>'
    )
    assert templates.component(
        "StatLink", href="https://s.example", external=True, card=Raw("<div>c</div>")
    ) == (
        '<a class="hn-statlink" href="https://s.example" rel="noopener noreferrer">'
        "<div>c</div></a>"
    )


ARROW = ' <svg class="hn-icon" aria-hidden="true"><use href="#i-arrow-down-up"/></svg>'


def test_the_admin_table_head_marks_the_sorted_column() -> None:
    columns = (
        {"label": "Title", "href": "/n?sort=title&d=asc", "sort": "descending"},
        {"label": "Done", "href": "/n?sort=done", "sort": ""},
        {"label": "Owner <x>", "href": "", "sort": ""},
    )
    head = Templates().component("AdminTableHead", select_all=True, columns=columns)
    assert head == (
        '<th class="hn-check" scope="col"><input type="checkbox" data-hn-select-all '
        'aria-label="Select all rows"></th>'
        '<th scope="col" aria-sort="descending"><a href="/n?sort=title&amp;d=asc">'
        f"Title{ARROW}</a></th>"
        '<th scope="col"><a href="/n?sort=done">Done</a></th>'
        '<th scope="col">Owner &lt;x&gt;</th>'
    )


def test_the_admin_table_rows_link_the_first_cell_and_mark_the_open_row() -> None:
    rows = (
        {
            "open": True,
            "key": "1",
            "title": "A&",
            "href": "/n/1",
            "cells": (Raw("<b>a</b>"), Raw("b")),
        },
        {"open": False, "key": "2", "title": "B", "href": "", "cells": (Raw("c"),)},
    )
    rendered = Templates().component(
        "AdminTableRows", rows=rows, select=True, span=3, nothing=Raw("")
    )
    check = '<td class="hn-check"><input type="checkbox" name="ids" value="{}" '
    check += 'data-hn-select-row aria-label="Select {}"></td>'
    assert rendered == (
        '<tr class="is-open">'
        + check.format("1", "A&amp;")
        + '<td><a class="hn-rowlink" href="/n/1"><b>a</b></a></td><td>b</td></tr>\n'
        + "<tr>"
        + check.format("2", "B")
        + "<td>c</td></tr>"
    )


def test_admin_table_rows_with_no_row_show_the_empty_message() -> None:
    rendered = Templates().component(
        "AdminTableRows", rows=(), select=False, span=2, nothing=Raw("<p>none</p>")
    )
    assert rendered == '<tr><td colspan="2"><p>none</p></td></tr>'


BAR = '<div class="hn-bulkbar" data-hn-bulkbar hidden>'


def test_the_bulk_bar_lists_delete_then_the_bulk_actions() -> None:
    actions = ({"name": "a&", "label": "Archive <all>"},)
    rendered = Templates().component("AdminBulkBar", delete=True, actions=actions)
    assert rendered == (
        BAR + "<span><strong data-hn-selected-count>0</strong> selected</span>"
        '<button class="hn-btn hn-danger-soft" type="submit" name="action" '
        'value="delete">Delete selected</button>'
        '<button class="hn-btn" type="submit" name="action" value="a&amp;">'
        "Archive &lt;all&gt;</button></div>"
    )
