"""Template-only components: ``components/Name.html`` files in the app's
templates directory (``[ui] templates`` in ``hinoki.toml``) or a renderer's
own directory (``ui.PageRenderer(templates=...)``), used from Python with
``ui.use(...)``, and checked when the application starts."""

from __future__ import annotations

import builtins
import datetime
import importlib
import logging
import os
import sys
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, core, http, ui
from hinoki.__main__ import main
from hinoki.admin.core import Admin
from hinoki.errors import RegistrationError
from hinoki.project import ProjectError, load_manifest
from hinoki.scaffold import create
from hinoki.testing import ASGIClient
from hinoki.ui import templates as ui_templates
from hinoki.ui.fragments import Fragments
from hinoki.ui.render import Context, render_blocks
from hinoki.ui.templates import Raw, TemplateError, Templates

PILL = (
    '<a class="pill" href="{{ href }}">{{ label }}'
    '{% if count %}<i class="count">{{ count }}</i>{% endif %}</a>'
)
CARD = (
    '<article class="card"><h3>{{ title }}</h3>'
    '{% use Badge tone="ok" icon="check" label=title /%}{{ children }}</article>'
)
NAV = (
    "<nav>{% for item in items %}{% use Pill href=item.href label=item.label /%}"
    "{% endfor %}</nav>"
)


def write_components(root: Path, **sources: str) -> Path:
    folder = root / "components"
    folder.mkdir(parents=True, exist_ok=True)
    for name, source in sources.items():
        (folder / f"{name}.html").write_text(source, encoding="utf-8")
    return root


@pytest.fixture
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """No renderer prepared by another test is known to ``ui.use``."""
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())


@pytest.fixture
def app_templates(tmp_path: Path) -> Path:
    return write_components(tmp_path / "templates", Pill=PILL, Card=CARD, Nav=NAV)


def prepared(directory: Path, **options: Any) -> ui.PageRenderer:
    pages = ui.PageRenderer(**options)
    pages.bind_app_templates(directory)
    pages.prepare()
    return pages


def render_with(templates: Templates, *blocks: object) -> str:
    ctx = Context(
        templates=templates,
        fragments=Fragments(templates, datetime.UTC),
        owner="ui page 'T'",
    )
    return str(render_blocks(ctx, blocks))


def page_html(pages: ui.PageRenderer, *blocks: ui.Block) -> str:
    return pages.document(ui.Page(*blocks, title="T"))


# -- ui.use ---------------------------------------------------------------------


def test_ui_use_is_a_block_with_its_values(fresh_registry: None) -> None:
    use = ui.use("Pill", href="/a", label="A")
    assert isinstance(use, ui.Use)
    assert isinstance(use, ui.Block)
    assert use.name == "Pill"
    assert dict(use.values) == {"href": "/a", "label": "A"}
    assert "Pill" in repr(use)


@pytest.mark.parametrize("name", ["pill", "Pill-x", "", "1Pill", "shop.Pill"])
def test_ui_use_takes_a_component_name(name: str) -> None:
    with pytest.raises(ValueError, match="uppercase letter"):
        ui.use(name)


def test_a_template_only_component_renders_on_a_ui_page(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    found = page_html(
        pages,
        ui.Section(
            "Links",
            ui.use("Pill", href="/orders", label="Orders <all>", count=3),
            ui.use("Pill", href="/drafts", label="Drafts"),
        ),
    )
    assert (
        '<a class="pill" href="/orders">Orders &lt;all&gt;<i class="count">3</i></a>'
        in found
    )
    assert '<a class="pill" href="/drafts">Drafts</a>' in found


def test_ui_use_escapes_raw_and_never_places_it_as_html(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    found = page_html(
        pages,
        ui.use("Pill", href="/x", label=Raw("<img src=x onerror=alert(1)>")),
        ui.use("Nav", items=[{"href": "/y", "label": Raw("<script>1</script>")}]),
    )
    assert "<img" not in found
    assert "<script>1" not in found
    assert "&lt;img src=x onerror=alert(1)&gt;" in found
    assert "&lt;script&gt;1&lt;/script&gt;" in found


def test_ui_use_children_are_blocks_rendered_as_html(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    found = page_html(
        pages,
        ui.use(
            "Card",
            title="Usage",
            children=[ui.Text("a <b>"), ui.use("Pill", href="/q", label="Quota")],
        ),
        ui.use("Card", title="One", children=ui.Text("single")),
    )
    assert '<article class="card"><h3>Usage</h3>' in found
    assert (
        '<span class="hn-badge hn-tone-ok"><svg class="hn-icon" aria-hidden="true">'
        '<use href="#i-check"/></svg>Usage</span>'
    ) in found
    assert '<p class="hn-page-text">a &lt;b&gt;</p>' in found
    assert '<a class="pill" href="/q">Quota</a></article>' in found
    assert '<p class="hn-page-text">single</p></article>' in found


def test_ui_use_loops_over_records_and_reaches_built_in_components(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    found = page_html(
        pages,
        ui.use(
            "Nav", items=[{"href": "/a", "label": "A"}, {"href": "/b", "label": "B"}]
        ),
        ui.use("Badge", tone="error", icon="clock", label="Late"),
    )
    assert (
        '<nav><a class="pill" href="/a">A</a><a class="pill" href="/b">B</a></nav>'
        in found
    )
    assert '<use href="#i-clock"/></svg>Late</span>' in found


def test_ui_use_goes_in_a_table_cell_and_a_details_value(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    page = ui.Page(
        ui.Table(("Link",), [(ui.use("Pill", href="/c", label="Cell"),)]),
        ui.Details({"Link": ui.use("Pill", href="/d", label="Detail")}),
        title="T",
    )
    found = pages.document(page)
    assert '<td><a class="pill" href="/c">Cell</a></td>' in found
    assert '<dd><a class="pill" href="/d">Detail</a></dd>' in found


def test_an_unsafe_address_given_to_ui_use_becomes_about_invalid(
    fresh_registry: None, app_templates: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pages = prepared(app_templates)
    with caplog.at_level(logging.WARNING, logger="hinoki.ui"):
        found = page_html(pages, ui.use("Pill", href="javascript:alert(1)", label="x"))
    assert 'href="about:invalid"' in found
    assert "Pill.href" in caplog.text
    assert "alert" not in caplog.text


def test_ui_use_checks_names_against_the_prepared_renderers(
    fresh_registry: None, app_templates: Path
) -> None:
    pages = prepared(app_templates)
    with pytest.raises(TypeError) as unknown_param:
        ui.use("Pill", hreff="/", label="x")
    assert str(unknown_param.value) == (
        "ui.use('Pill', hreff=...): Pill has no parameter hreff in any "
        "configured theme; did you mean href?"
    )
    with pytest.raises(TypeError) as unknown_name:
        ui.use("Pil", href="/")
    assert str(unknown_name.value) == (
        "ui.use('Pil'): no component named Pil in any configured renderer; "
        "did you mean Pill?"
    )
    assert pages  # kept alive: the registry holds renderers weakly


def test_without_a_prepared_renderer_ui_use_is_checked_when_rendered(
    fresh_registry: None, app_templates: Path
) -> None:
    use = ui.use("Pill", label="x")  # nothing to check against yet
    pages = prepared(app_templates, theme="paper")
    with pytest.raises(TemplateError) as missing:
        page_html(pages, use)
    message = str(missing.value)
    assert message.startswith("ui.use('Pill') placed by ui page 'T' (theme paper): ")
    assert "Pill needs href" in message


def test_a_renderer_without_the_component_refuses_it_when_rendered(
    fresh_registry: None,
) -> None:
    use = ui.use("Pill", href="/", label="x")  # nothing prepared: not checked yet
    other = ui.PageRenderer()
    other.prepare()  # no app templates: Pill is unknown here
    with pytest.raises(TemplateError, match="no component named Pill"):
        page_html(other, use)


@pytest.mark.parametrize("stricter_first", [False, True])
def test_differing_required_parameters_are_warned_when_prepared(
    fresh_registry: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    stricter_first: bool,
) -> None:
    first = write_components(tmp_path / "a", Tag="<b>{{ label }}</b>")
    second = write_components(
        tmp_path / "b", Tag='<b title="{{ hint }}">{{ label }}</b>'
    )
    if stricter_first:
        first, second = second, first
    kept = prepared(first)
    with caplog.at_level(logging.WARNING, logger="hinoki.ui"):
        other = ui.PageRenderer(assets="/_other")
        other.bind_app_templates(second)
        other.prepare()
    assert "Tag needs hint in" in caplog.text
    assert "ui.use calls must pass it" in caplog.text
    assert kept


# -- the app templates directory ------------------------------------------------


def test_a_bad_call_site_stops_startup_with_its_position(
    fresh_registry: None, tmp_path: Path
) -> None:
    root = write_components(
        tmp_path / "templates",
        Pill=PILL,
        Bar='<nav>\n  {% use Pill hreff="/" label="x" /%}</nav>',
    )
    with pytest.raises(TemplateError) as found:
        prepared(root)
    first = found.value.problems[0]
    assert first[1] == "unknown_parameter"
    assert first[0].endswith("templates/components/Bar.html")
    assert (first[2], first[3]) == (2, 6)
    assert "did you mean href?" in first[4]
    assert "Pill needs href" in str(found.value.problems)


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"components/pill.html": "<p></p>"}, "uppercase first letter"),
        ({"Card.html": "<p></p>"}, "sits directly in components/"),
        ({"components/sub/Card.html": "<p></p>"}, "sits directly in components/"),
        ({"components/Card.html": "<script>1</script>"}, "<script>"),
        ({"components/Card.html": b"\xff"}, "not valid UTF-8"),
    ],
)
def test_a_bad_file_in_a_templates_directory_is_named(
    fresh_registry: None, tmp_path: Path, files: dict[str, str | bytes], message: str
) -> None:
    root = tmp_path / "templates"
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    with pytest.raises(TemplateError) as found:
        prepared(root)
    assert message in str(found.value)


def test_a_symbolic_link_in_a_templates_directory_is_refused(
    fresh_registry: None, tmp_path: Path
) -> None:
    root = write_components(tmp_path / "templates", Pill=PILL)
    (tmp_path / "outside.html").write_text("<p>{{ x }}</p>", encoding="utf-8")
    os.symlink(tmp_path / "outside.html", root / "components" / "Row.html")
    with pytest.raises(TemplateError, match="a symbolic link is refused"):
        prepared(root)


def test_other_files_in_a_templates_directory_are_ignored(
    fresh_registry: None, tmp_path: Path
) -> None:
    root = write_components(tmp_path / "templates", Pill=PILL)
    (root / "components" / "notes.txt").write_text("{{ broken", encoding="utf-8")
    (root / "admin.css").write_text("p {}", encoding="utf-8")
    pages = prepared(root)
    assert "Pill" in page_html(pages, ui.use("Pill", href="/", label="Pill"))


def test_a_missing_app_templates_directory_is_an_error(
    fresh_registry: None, tmp_path: Path
) -> None:
    pages = ui.PageRenderer()
    pages.bind_app_templates(tmp_path / "nowhere")
    with pytest.raises(TemplateError) as found:
        pages.prepare()
    assert str(found.value) == (
        f"app templates: the directory {tmp_path / 'nowhere'} does not exist"
    )


# -- PageRenderer(templates=...) -------------------------------------------------


def test_a_renderer_directory_adds_components_and_wins_over_the_app(
    fresh_registry: None, tmp_path: Path, app_templates: Path
) -> None:
    own = write_components(
        tmp_path / "pages_ui",
        Pill='<a class="own-pill" href="{{ href }}">{{ label }}</a>',
        Stamp="<s>{{ text }}</s>",
    )
    pages = prepared(app_templates, templates=own)
    found = page_html(
        pages,
        ui.use("Pill", href="/", label="P"),
        ui.use("Stamp", text="S"),
        ui.use("Nav", items=[{"href": "/n", "label": "N"}]),
    )
    assert '<a class="own-pill" href="/">P</a>' in found
    assert "<s>S</s>" in found
    assert '<nav><a class="own-pill" href="/n">N</a></nav>' in found


def test_a_relative_renderer_directory_resolves_against_the_current_directory(
    fresh_registry: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_components(tmp_path / "pages_ui", Stamp="<s>{{ text }}</s>")
    monkeypatch.chdir(tmp_path)
    pages = ui.PageRenderer(templates="pages_ui")
    pages.prepare()
    assert "<s>x</s>" in page_html(pages, ui.use("Stamp", text="x"))
    missing = ui.PageRenderer(templates="gone")
    with pytest.raises(TemplateError) as found:
        missing.prepare()
    assert str(found.value) == (
        f"PageRenderer(templates='gone'): the directory {tmp_path / 'gone'} "
        f"does not exist (resolved against {tmp_path}, the current directory)"
    )


def test_a_renderer_directory_refuses_a_legacy_admin_file_name(
    fresh_registry: None, tmp_path: Path
) -> None:
    own = write_components(
        tmp_path / "pages_ui", **{"shell": "<div>{{{ content }}}</div>"}
    )
    pages = ui.PageRenderer(templates=own)
    with pytest.raises(TemplateError) as found:
        pages.prepare()
    assert "components/shell.html" in str(found.value)
    assert "name it components/AdminShell.html" in str(found.value)


def test_a_renderer_reads_no_file_until_it_is_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_components(tmp_path / "pages_ui", Stamp="<s>{{ text }}</s>")

    def refuse(*args: object, **kwargs: object) -> Any:
        raise AssertionError("a file was read")

    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(Path, "read_text", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    monkeypatch.setattr(Path, "iterdir", refuse)
    monkeypatch.setattr(Path, "glob", refuse)
    pages = ui.PageRenderer(templates=tmp_path / "pages_ui")
    pages.bind_app_templates(tmp_path / "templates")
    assert pages.templates_directory == tmp_path / "pages_ui"


def test_renderer_templates_must_be_a_path() -> None:
    with pytest.raises(TypeError, match="templates must be a path"):
        ui.PageRenderer(templates=3)  # type: ignore[arg-type]


# -- the admin ------------------------------------------------------------------


def test_an_admin_renders_app_components(
    fresh_registry: None, app_templates: Path
) -> None:
    site = Admin()
    site.bind_app_templates(app_templates)
    site.prepare()
    found = render_with(site.templates, ui.use("Pill", href="/a", label="A"))
    assert found == '<a class="pill" href="/a">A</a>'


# -- the file name grammar --------------------------------------------------------


def test_the_component_file_grammar_comes_from_the_engine() -> None:
    assert core.component_file_name("components/Badge.html") == "Badge"
    with pytest.raises(ValueError, match="uppercase first letter"):
        core.component_file_name("components/pill.html")
    with pytest.raises(ValueError, match=r"'\.\.' is refused"):
        core.component_file_name("components/../Badge.html")


# -- hinoki.toml ----------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    forget_sample()
    root = create("sample", tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.syspath_prepend(str(root))
    yield root
    forget_sample()


def forget_sample() -> None:
    for module in [m for m in sys.modules if m.split(".")[0] == "sample"]:
        del sys.modules[module]


def declare_templates(project: Path, value: str = '"templates"') -> None:
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + f"\n[ui]\ntemplates = {value}\n",
        encoding="utf-8",
    )


def test_the_manifest_declares_the_app_templates_directory(project: Path) -> None:
    declare_templates(project)
    manifest = load_manifest(project / "hinoki.toml")
    assert manifest.ui_templates == "templates"
    assert manifest.templates_directory == project / "templates"


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("templates = 3", "[ui] templates must be a directory"),
        ('templates = ""', "[ui] templates must be a directory"),
        ('template = "x"', "unknown key 'template' in [ui]; the keys are templates"),
    ],
)
def test_a_bad_ui_table_is_refused(project: Path, table: str, message: str) -> None:
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + f"\n[ui]\n{table}\n", encoding="utf-8"
    )
    with pytest.raises(ProjectError) as found:
        load_manifest(manifest)
    assert message in str(found.value)


async def test_the_app_templates_reach_every_included_renderer(
    fresh_registry: None, project: Path
) -> None:
    declare_templates(project)
    write_components(project / "templates", Pill=PILL)
    pages = ui.PageRenderer()

    @http.get("/links", renderers=[pages])
    async def links() -> ui.Page:
        return ui.Page(ui.use("Pill", href="/x", label="X"), title="Links")

    main_module = importlib.import_module("sample.main")
    app: Hinoki = main_module.app
    app.include(pages, links)
    async with ASGIClient(app) as client:
        found = await client.get("/links")
    assert found.status == 200
    assert '<a class="pill" href="/x">X</a>' in found.body


async def test_a_class_without_an_inline_template_uses_the_app_file(
    fresh_registry: None, project: Path
) -> None:
    class LedgerValue(ui.Component):
        label: str

    declare_templates(project)
    write_components(project / "templates", LedgerValue="<b>{{ label }}</b>")
    pages = ui.PageRenderer()

    @http.get("/typed-value", renderers=[pages])
    async def typed_value() -> ui.Page:
        return ui.Page(LedgerValue(label="<quoted>"), title="Typed value")

    app: Hinoki = importlib.import_module("sample.main").app
    app.include(pages, typed_value)
    async with ASGIClient(app) as client:
        reply = await client.get("/typed-value")
    assert reply.status == 200
    assert "<b>&lt;quoted&gt;</b>" in reply.body


def test_a_renderer_template_can_override_an_inline_class_template(
    fresh_registry: None, tmp_path: Path
) -> None:
    class LedgerValue(ui.Component):
        template = "<b>{{ label }}</b>"
        label: str

    directory = write_components(
        tmp_path / "overrides", LedgerValue="<i>{{ label }}</i>"
    )
    pages = ui.PageRenderer(templates=directory)
    pages.prepare()
    assert "<i>&lt;quoted&gt;</i>" in page_html(pages, LedgerValue(label="<quoted>"))


def test_a_missing_declared_directory_stops_startup(
    fresh_registry: None, project: Path
) -> None:
    declare_templates(project, '"missing"')
    app: Hinoki = importlib.import_module("sample.main").app
    app.include(ui.PageRenderer())
    with pytest.raises(RegistrationError) as found:
        app.prepare()
    assert str(found.value) == (
        f"[ui] templates in hinoki.toml: the directory {project / 'missing'} does "
        f"not exist (resolved against {project}, the directory of hinoki.toml)"
    )


def test_check_reports_a_bad_app_template(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare_templates(project)
    write_components(project / "templates", Bar="<p>{% use Nowhere /%}</p>")
    assert main(["check"]) == 2
    err = capsys.readouterr().err
    assert "templates/components/Bar.html:1:7" in err
    assert "no component named Nowhere" in err


def test_check_passes_good_app_templates(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declare_templates(project)
    write_components(project / "templates", Pill=PILL)
    assert main(["check"]) != 2
    assert "error:" not in capsys.readouterr().err


def test_a_templates_directory_cannot_replace_a_built_in_component(
    fresh_registry: None, tmp_path: Path
) -> None:
    root = write_components(tmp_path / "templates", Badge="<b>{{ label }}</b>")
    with pytest.raises(TemplateError) as found:
        prepared(root)
    assert str(found.value).endswith(
        "templates/components/Badge.html: Badge is a built-in component; a "
        "templates directory adds components and does not replace a built-in one"
    )
