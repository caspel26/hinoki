"""Choosing a theme by name or by path: ``Admin(theme=...)``,
``ui.PageRenderer(theme=...)``, ``admin.theme``, ``[ui] theme`` in
``hinoki.toml`` and themes installed through ``hinoki.themes`` entry points.
A name or a path is read when the application starts, never before."""

from __future__ import annotations

import importlib
import sys
import types
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki import Access, Hinoki, http, ui
from hinoki.admin import Admin
from hinoki.admin.themes import THEMES
from hinoki.auth import BaseAuth
from hinoki.errors import RegistrationError
from hinoki.project import ProjectError, load_manifest
from hinoki.scaffold import create
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient
from hinoki.ui import templates as ui_templates
from hinoki.ui import theme_sources

LONG = "s" * 40


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


def write_theme(root: Path, name: str = "ledger", extends: str = "studio") -> Path:
    (root / "components").mkdir(parents=True, exist_ok=True)
    (root / "theme.toml").write_text(
        f'[theme]\nname = "{name}"\nlabel = "{name.title()}"\ncontract = 1\n'
        f'extends = "{extends}"\n[tokens.light]\naccent = "#0f5132"\n',
        encoding="utf-8",
    )
    (root / "components" / "PageHeader.html").write_text(
        f'<header class="{name}-head">{{{{ title }}}}</header>', encoding="utf-8"
    )
    return root


def site(**options: object) -> Admin:
    return Admin(access=Access(auth=Nobody()), secret=LONG, **options)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())


# -- names and paths -------------------------------------------------------------


def test_a_path_is_read_only_when_the_admin_starts(tmp_path: Path) -> None:
    admin = site(theme=tmp_path / "missing")
    with pytest.raises(ValueError, match=r"theme\.toml"):
        admin.prepare()


def test_a_path_theme_styles_the_admin(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger")
    admin = site(theme=root)
    admin.prepare()
    assert admin.theme.name == "ledger"
    assert "--hn-accent:#0f5132;" in admin.templates.stylesheet().decode()


def test_a_relative_path_string_is_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_theme(tmp_path / "themes" / "ledger")
    monkeypatch.chdir(tmp_path)
    admin = site(theme="themes/ledger")
    admin.prepare()
    assert admin.theme.name == "ledger"


def test_an_unknown_name_is_refused_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(theme_sources, "entry_points", lambda **_: [])
    with pytest.raises(ValueError, match="unknown theme 'neon'"):
        site(theme="neon")
    with pytest.raises(ValueError, match="unknown theme 'neon'"):
        ui.PageRenderer(theme="neon")


def test_a_theme_of_another_type_is_refused() -> None:
    with pytest.raises(TypeError, match="theme"):
        site(theme=3)


def test_the_renderer_names_its_path_before_it_starts(tmp_path: Path) -> None:
    pages = ui.PageRenderer(theme=tmp_path / "ledger")
    assert str(tmp_path / "ledger") in repr(pages)


async def test_a_page_renderer_loads_its_path_theme_when_it_starts(
    tmp_path: Path,
) -> None:
    pages = ui.PageRenderer(theme=write_theme(tmp_path / "ledger"))

    @http.get("/p", renderers=[pages])
    async def page() -> ui.Page:
        return ui.Page(title="P")

    async with ASGIClient(Hinoki(include=[pages, page])) as client:
        found = await client.get("/p")
        css = await client.get("/_ui/ledger.css", query=f"v={pages.prepared.token}")
    assert '<header class="ledger-head">P</header>' in found.body
    assert 'data-theme="ledger"' in found.body
    assert css.status == 200


def test_a_missing_path_stops_startup(tmp_path: Path) -> None:
    pages = ui.PageRenderer(theme=tmp_path / "missing")
    app = Hinoki(include=[pages])
    with pytest.raises(RegistrationError, match="missing"):
        app.prepare()


# -- settings ----------------------------------------------------------------------


def test_the_admin_setting_takes_a_path(tmp_path: Path) -> None:
    root = write_theme(tmp_path / "ledger")
    settings = AppSettings(admin=AdminSettings(secret=Secret(LONG), theme=str(root)))
    settings.validate()
    admin = site()
    Hinoki(settings=settings, include=[admin]).prepare()
    assert admin.theme.name == "ledger"


def test_the_admin_setting_still_refuses_an_unknown_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(theme_sources, "entry_points", lambda **_: [])
    with pytest.raises(ValueError, match="unknown theme 'neon'"):
        AppSettings(admin=AdminSettings(secret=Secret(LONG), theme="neon")).validate()


# -- hinoki.toml -------------------------------------------------------------------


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


def declare_theme(project: Path, value: str) -> None:
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + f"\n[ui]\ntheme = {value}\n",
        encoding="utf-8",
    )


def test_the_manifest_declares_the_ui_theme(project: Path) -> None:
    declare_theme(project, '"themes/ledger"')
    assert load_manifest(project / "hinoki.toml").ui_theme == "themes/ledger"


def test_a_bad_ui_theme_is_refused(project: Path) -> None:
    declare_theme(project, "3")
    with pytest.raises(ProjectError, match=r"\[ui\] theme must be"):
        load_manifest(project / "hinoki.toml")


def sample_app() -> Hinoki:
    app: Hinoki = importlib.import_module("sample.main").app
    return app


def test_the_ui_theme_is_the_default_of_every_renderer_and_admin(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_theme(project / "themes" / "ledger")
    declare_theme(project, '"themes/ledger"')
    monkeypatch.chdir(tmp_path)  # relative to hinoki.toml, not to the cwd
    pages, admin = ui.PageRenderer(), site()
    explicit = ui.PageRenderer(assets="/_paper", theme="paper")
    app = sample_app()
    app.include(pages, explicit, admin.api())
    app.prepare()
    assert pages.theme.name == "ledger"
    assert admin.theme.name == "ledger"
    assert explicit.theme is THEMES["paper"]


def test_an_admin_theme_wins_over_the_ui_theme(project: Path) -> None:
    write_theme(project / "themes" / "ledger")
    declare_theme(project, '"themes/ledger"')
    admin = site(theme="bento")
    app = sample_app()
    app.include(admin.api())
    app.prepare()
    assert admin.theme is THEMES["bento"]


def test_the_admin_setting_wins_over_the_ui_theme(project: Path) -> None:
    write_theme(project / "themes" / "ledger")
    declare_theme(project, '"themes/ledger"')
    admin = site()
    app = sample_app()
    app.include(admin.api())
    admin.bind_settings(AdminSettings(secret=Secret(LONG), theme="paper"))
    app.prepare()
    assert admin.theme is THEMES["paper"]


def test_an_admin_path_is_relative_to_the_manifest(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_theme(project / "themes" / "ledger")
    monkeypatch.chdir(tmp_path)
    admin = site(theme="themes/ledger")
    app = sample_app()
    app.include(admin.api())
    app.prepare()
    assert admin.theme.name == "ledger"


def test_a_missing_ui_theme_names_where_it_was_resolved(project: Path) -> None:
    declare_theme(project, '"themes/missing"')
    app = sample_app()
    app.include(ui.PageRenderer())
    with pytest.raises(RegistrationError) as found:
        app.prepare()
    message = str(found.value)
    assert "[ui] theme in hinoki.toml" in message
    assert f"resolved against {project}" in message


# -- installed themes --------------------------------------------------------------


class Entry:
    def __init__(self, name: str, value: str, dist: str = "ledger-theme") -> None:
        self.name = name
        self.value = value
        self.dist = types.SimpleNamespace(name=dist)


@pytest.fixture
def installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Entry]]:
    write_theme(tmp_path / "site" / "ledger_theme", "ledger")
    (tmp_path / "site" / "ledger_theme" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path / "site"))
    found = [Entry("ledger", "ledger_theme")]
    monkeypatch.setattr(theme_sources, "entry_points", lambda **_: list(found))
    yield found
    sys.modules.pop("ledger_theme", None)


def test_an_installed_theme_is_found_by_name(installed: list[Entry]) -> None:
    admin = site(theme="ledger")
    admin.prepare()
    assert admin.theme.name == "ledger"
    assert "ledger_theme" not in sys.modules  # located, never imported


def test_an_installed_theme_can_be_a_parent(
    installed: list[Entry], tmp_path: Path
) -> None:
    child = write_theme(tmp_path / "child", "child", extends="ledger")
    theme = ui.Theme.load(child)
    assert [each.name for each in theme.chain] == ["child", "ledger"]
    assert theme.light["accent"] == "#0f5132"


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (Entry("ledger", "ledger_theme.sub"), "top-level package"),
        (Entry("ledger", "ledger_theme:obj"), "top-level package"),
        (Entry("studio", "ledger_theme"), "built-in"),
        (Entry("ledger", "ledger_theme", dist="other-dist"), "two distributions"),
        (Entry("Ledger", "ledger_theme"), "theme name"),
        (Entry("ledger", "no_such_package"), "cannot be found"),
    ],
)
def test_a_bad_installed_theme_is_refused(
    installed: list[Entry], entry: Entry, reason: str
) -> None:
    installed.append(entry)
    with pytest.raises(ValueError, match=reason):
        site(theme="ledger").prepare()


def test_an_installed_theme_named_otherwise_is_refused(
    installed: list[Entry], tmp_path: Path
) -> None:
    installed[0] = Entry("other", "ledger_theme")
    with pytest.raises(ValueError, match="names itself 'ledger'"):
        site(theme="other").prepare()


def test_a_zipped_install_is_refused(
    installed: list[Entry], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = types.SimpleNamespace(
        submodule_search_locations=[str(tmp_path / "themes.zip" / "ledger_theme")]
    )
    monkeypatch.setattr(theme_sources, "find_spec", lambda _name: spec)
    with pytest.raises(ValueError, match="zipped"):
        site(theme="ledger").prepare()
