"""A directory theme's ``components/`` are a level of the component chain:
above the app's templates and the built-ins, below a renderer's own
directory, with the components of its ``extends`` chain under it."""

from __future__ import annotations

import weakref
from pathlib import Path

import pytest

from hinoki import Access, Hinoki, ui
from hinoki.admin import Admin, Link, Page, PageRequest, Section
from hinoki.auth import BaseAuth, Caller
from hinoki.db import DatabaseModule
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient
from hinoki.ui import templates as ui_templates
from hinoki.ui.templates import Raw, TemplateError

LEDGER_DOCUMENT = (
    '{% use parent %}{{ children }}{% section footer %}<footer class="lg-footer">'
    "Ledger</footer>{% endsection %}{% enduse %}"
)


def write_theme(
    root: Path,
    name: str,
    *,
    extends: str = "studio",
    css: str = "",
    **components: str,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    styles = 'css = ["theme.css"]\n' if css else ""
    (root / "theme.toml").write_text(
        f'[theme]\nname = "{name}"\nlabel = "{name.title()}"\ncontract = 1\n'
        f'extends = "{extends}"\n{styles}',
        encoding="utf-8",
    )
    if css:
        (root / "theme.css").write_text(css, encoding="utf-8")
    if components:
        folder = root / "components"
        folder.mkdir(exist_ok=True)
        for component, source in components.items():
            (folder / f"{component}.html").write_text(source, encoding="utf-8")
    return root


def write_components(root: Path, **sources: str) -> Path:
    folder = root / "components"
    folder.mkdir(parents=True, exist_ok=True)
    for name, source in sources.items():
        (folder / f"{name}.html").write_text(source, encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())


def page_html(pages: ui.PageRenderer, *blocks: ui.Block) -> str:
    pages.prepare()
    return pages.document(ui.Page(*blocks, title="T"))


def test_a_theme_component_replaces_a_built_in_one(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger",
        "ledger",
        PageHeader='<header class="lg-head"><h1>{{ title }}</h1></header>',
    )
    html = page_html(ui.PageRenderer(theme=ui.Theme.load(root)))
    assert '<header class="lg-head"><h1>T</h1></header>' in html
    assert "hn-pageheader" not in html


def test_a_theme_adds_components_for_ui_use(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger", "ledger", Pill='<a class="lg-pill">{{ label }}</a>'
    )
    html = page_html(
        ui.PageRenderer(theme=ui.Theme.load(root)), ui.use("Pill", label="<x>")
    )
    assert '<a class="lg-pill">&lt;x&gt;</a>' in html


def test_a_theme_document_extends_the_built_in_one(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger", "ledger", Document=LEDGER_DOCUMENT)
    theme = ui.Theme.load(root)
    html = page_html(ui.PageRenderer(theme=theme))
    assert '<footer class="lg-footer">Ledger</footer></body>' in html
    assert '<a class="hn-skip" href="#main">' in html


def test_the_admin_renders_theme_components(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger",
        "ledger",
        PageHeader='<header class="lg-head">{{ title }}</header>',
    )
    site = Admin(theme=ui.Theme.load(root), secret="s" * 40)
    site.prepare()
    header = site.templates.component(
        "PageHeader", title="Orders", subtitle="", actions=Raw("")
    )
    assert header == '<header class="lg-head">Orders</header>'


def test_precedence_is_renderer_then_theme_then_app_templates(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger",
        "ledger",
        Pill="<i>theme {{ label }}</i>",
        Chip="<i>theme chip {{ label }}</i>",
    )
    own = write_components(tmp_path / "own", Pill="<b>own {{ label }}</b>")
    app = write_components(
        tmp_path / "app",
        Chip="<s>app chip {{ label }}</s>",
        Tag="<s>app tag {{ label }}</s>",
    )
    pages = ui.PageRenderer(theme=ui.Theme.load(root), templates=own)
    pages.bind_app_templates(app)
    html = page_html(
        pages,
        ui.use("Pill", label="p"),
        ui.use("Chip", label="c"),
        ui.use("Tag", label="t"),
    )
    assert "<b>own p</b>" in html
    assert "<i>theme chip c</i>" in html
    assert "<s>app tag t</s>" in html


def test_a_child_theme_reads_its_parent_directory(tmp_path: Path) -> None:
    write_theme(
        tmp_path / "base",
        "base",
        css=".base { color: var(--hn-accent) }",
        Pill="<i>base {{ label }}</i>",
        Chip="<i>base chip {{ label }}</i>",
    )
    child = write_theme(
        tmp_path / "child",
        "child",
        extends="../base",
        css=".child { color: var(--hn-text) }",
        Pill="<b>child {{ label }}</b>",
    )
    theme = ui.Theme.load(child)
    assert [each.name for each in theme.chain] == ["child", "base"]
    css = theme.tokens_css()
    assert css.index(".base {") < css.index(".child {")
    html = page_html(
        ui.PageRenderer(theme=theme),
        ui.use("Pill", label="p"),
        ui.use("Chip", label="c"),
    )
    assert "<b>child p</b>" in html
    assert "<i>base chip c</i>" in html


def test_use_parent_reaches_the_parent_theme(tmp_path: Path) -> None:
    write_theme(
        tmp_path / "base", "base", PageHeader='<header class="b">{{ title }}</header>'
    )
    child = write_theme(
        tmp_path / "child",
        "child",
        extends="../base",
        PageHeader='<div class="c">{% use parent %}{% enduse %}</div>',
    )
    html = page_html(ui.PageRenderer(theme=ui.Theme.load(child)))
    assert '<div class="c"><header class="b">T</header></div>' in html


def test_a_child_theme_inherits_tokens_through_a_directory_parent(
    tmp_path: Path,
) -> None:
    write_theme(tmp_path / "base", "base")
    (tmp_path / "base" / "theme.toml").write_text(
        '[theme]\nname = "base"\nlabel = "Base"\ncontract = 1\n'
        'edit = "page"\n[tokens.light]\naccent = "#0f5132"\n',
        encoding="utf-8",
    )
    child = write_theme(tmp_path / "child", "child", extends="../base")
    theme = ui.Theme.load(child)
    assert theme.light["accent"] == "#0f5132"
    assert theme.edit == "page"
    assert theme.light["text"] == ui.THEMES["studio"].light["text"]


def test_a_cycle_of_parents_is_refused(tmp_path: Path) -> None:
    write_theme(tmp_path / "a", "a", extends="../b")
    write_theme(tmp_path / "b", "b", extends="../a")
    with pytest.raises(ValueError, match="cycle") as found:
        ui.Theme.load(tmp_path / "a")
    assert "a -> b -> a" in str(found.value)


def test_a_chain_longer_than_four_is_refused(tmp_path: Path) -> None:
    write_theme(tmp_path / "t0", "t0")
    for index in range(1, 6):
        write_theme(tmp_path / f"t{index}", f"t{index}", extends=f"../t{index - 1}")
    ui.Theme.load(tmp_path / "t3")
    with pytest.raises(ValueError, match="at most 4"):
        ui.Theme.load(tmp_path / "t5")


def test_two_themes_of_one_name_in_a_chain_are_refused(tmp_path: Path) -> None:
    write_theme(tmp_path / "base", "same")
    child = write_theme(tmp_path / "child", "same", extends="../base")
    with pytest.raises(ValueError, match="'same' twice"):
        ui.Theme.load(child)


def test_a_parent_without_base_styles_refuses_layout_in_the_child(
    tmp_path: Path,
) -> None:
    write_theme(tmp_path / "bare", "bare", extends="none")
    child = write_theme(tmp_path / "child", "child", extends="../bare")
    manifest = child / "theme.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + 'layout = "rail"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match=r"select base\.css structures"):
        ui.Theme.load(child)


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("<script>alert(1)</script>", "refused in a theme"),
        ('<script src="/x.js"></script>', "refused in a theme"),
        ('<p onclick="x()">{{ title }}</p>', "on"),
        ('<p style="color:red">{{ title }}</p>', "style"),
    ],
)
def test_a_theme_component_holds_no_script_or_inline_style(
    tmp_path: Path, source: str, reason: str
) -> None:
    root = write_theme(tmp_path / "ledger", "ledger", PageHeader=source)
    pages = ui.PageRenderer(theme=ui.Theme.load(root))
    with pytest.raises(TemplateError, match=reason):
        pages.prepare()


def test_a_theme_override_reads_only_contract_values(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger", "ledger", PageHeader="<h1>{{ secret_value }}</h1>"
    )
    pages = ui.PageRenderer(theme=ui.Theme.load(root))
    with pytest.raises(TemplateError, match="secret_value"):
        pages.prepare()


def test_a_linked_theme_component_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside.html"
    outside.write_text("<p>{{ title }}</p>", encoding="utf-8")
    root = write_theme(tmp_path / "ledger", "ledger", Pill="<i>{{ label }}</i>")
    (root / "components" / "PageHeader.html").symlink_to(outside)
    with pytest.raises((ValueError, TemplateError), match="symbolic link"):
        ui.PageRenderer(theme=ui.Theme.load(root)).prepare()


def test_a_linked_components_directory_is_refused(tmp_path: Path) -> None:
    elsewhere = write_components(tmp_path / "elsewhere", Pill="<i>{{ label }}</i>")
    root = write_theme(tmp_path / "ledger", "ledger")
    (root / "components").symlink_to(elsewhere / "components")
    with pytest.raises((ValueError, TemplateError), match="symbolic link"):
        ui.PageRenderer(theme=ui.Theme.load(root)).prepare()


def test_a_linked_folder_inside_components_is_refused(tmp_path: Path) -> None:
    elsewhere = write_components(tmp_path / "elsewhere", Pill="<i>{{ label }}</i>")
    root = write_theme(tmp_path / "ledger", "ledger", Chip="<i>{{ label }}</i>")
    (root / "components" / "more").symlink_to(elsewhere / "components")
    with pytest.raises((ValueError, TemplateError), match="symbolic link"):
        ui.PageRenderer(theme=ui.Theme.load(root)).prepare()


def test_a_theme_names_its_components_after_the_contract(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger", "ledger", navitem="<a>{{ label }}</a>")
    with pytest.raises(TemplateError, match="AdminNavItem"):
        ui.PageRenderer(theme=ui.Theme.load(root)).prepare()


def test_a_theme_document_reads_the_site_of_a_ui_page(tmp_path: Path) -> None:
    root = write_theme(
        tmp_path / "ledger",
        "ledger",
        Document="{% use parent %}{{ children }}{% section footer %}<p>{{ site }}</p>"
        "{% endsection %}{% enduse %}",
    )
    html = page_html(ui.PageRenderer(site="Support", theme=ui.Theme.load(root)))
    assert "<title>T · Support</title>" in html
    assert "<p>Support</p></body>" in html


class Open(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> Caller[str]:
        return Caller(id="ops", user="ops", permissions=frozenset({"*"}))


NAV_DATA = (
    "{% for item in nav_items %}[{{ item.group }}|{{ item.label }}|{{ item.href }}|"
    "{{ item.icon }}{% if item.current %}|current{% endif %}]{% endfor %}"
    "{% for item in extra_items %}({{ item.label }}|{{ item.href }}){% endfor %}"
)


@pytest.mark.parametrize("component", ["AdminShell", "AdminSidebar"])
async def test_a_theme_reads_the_navigation_as_data(
    tmp_path: Path, component: str
) -> None:
    main = '<main id="main" tabindex="-1">{{ content }}</main>'
    source = NAV_DATA + main if component == "AdminShell" else NAV_DATA
    root = write_theme(tmp_path / "ledger", "ledger", **{component: source})
    secret = Secret("s" * 40)
    site = Admin(
        access=Access(auth=Open(), permissions=[]),
        secret=secret,
        theme=ui.Theme.load(root),
        links=(Link("Docs", "/docs", "file-text"),),
    )

    @site.page("/usage", title="Usage", icon="layers")
    async def usage(page: PageRequest[None]) -> Page:
        return Page(Section("Usage"))

    @site.page("/lookup", title="Lookup", nav_group="Support")
    async def lookup(page: PageRequest[None]) -> Page:
        return Page(Section("Lookup"))

    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=secret)),
        include=[site],
        modules=[DatabaseModule(f"sqlite://{tmp_path / 'nav.sqlite3'}", max_size=1)],
    )
    async with ASGIClient(app) as client:
        html = str((await client.get("/admin/usage")).body)
    assert (
        "[|Overview|/admin|house][|Usage|/admin/usage|layers|current]"
        "[Support|Lookup|/admin/lookup|file-text](Docs|/docs)"
    ) in html
