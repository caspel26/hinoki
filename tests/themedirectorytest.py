"""Directory themes validate deployment files before a renderer uses them."""

from pathlib import Path

import pytest

from hinoki import ui

MANIFEST = """[theme]
name = "ledger"
label = "Ledger"
contract = 1
css = ["ledger.css"]

[tokens.light]
accent = "#0f5132"
"""


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    (tmp_path / "theme.toml").write_text(MANIFEST, encoding="utf-8")
    (tmp_path / "ledger.css").write_text(".hn-main { color: var(--hn-accent) }")
    return tmp_path


def test_directory_theme_inherits_tokens_and_adds_styles(directory: Path) -> None:
    theme = ui.Theme.load(directory)
    assert (theme.name, theme.label, theme.edit) == ("ledger", "Ledger", "drawer")
    assert theme.light["accent"] == "#0f5132"
    assert theme.light["text"] == ui.THEMES["studio"].light["text"]
    assert theme.tokens_css().endswith(".hn-main { color: var(--hn-accent) }")


def test_a_theme_with_no_parent_can_omit_tokens(directory: Path) -> None:
    manifest = directory / "theme.toml"
    manifest.write_text(
        MANIFEST.replace("contract = 1", 'contract = 1\nextends = "none"')
    )
    theme = ui.Theme.load(directory)
    assert theme.dark == {} and theme.fixed == {}


def test_a_theme_with_no_parent_omits_the_renderer_base_styles(directory: Path) -> None:
    manifest = directory / "theme.toml"
    manifest.write_text(
        MANIFEST.replace("contract = 1", 'contract = 1\nextends = "none"')
    )
    theme = ui.Theme.load(directory)
    pages = ui.PageRenderer(theme=theme)
    pages.prepare()
    stylesheet = pages.prepared.stylesheet.decode()
    assert ".hn-main { color: var(--hn-accent) }" in stylesheet
    assert "--hn-drawer-w" not in stylesheet
    assert ".hn-skip" not in stylesheet


@pytest.mark.parametrize(
    ("addition", "reason"),
    [
        ("layout = 'rail'", "select base.css structures"),
        ("mystery = true", "unknown key mystery"),
    ],
)
def test_a_theme_manifest_refuses_inapplicable_keys(
    directory: Path, addition: str, reason: str
) -> None:
    manifest = directory / "theme.toml"
    manifest.write_text(
        MANIFEST.replace("contract = 1", f'contract = 1\nextends = "none"\n{addition}')
    )
    with pytest.raises(ValueError, match=reason):
        ui.Theme.load(directory)


def test_a_link_to_an_asset_is_refused(directory: Path) -> None:
    assets = directory / "assets"
    assets.mkdir()
    (assets / "mark.svg").symlink_to(directory / "ledger.css")
    with pytest.raises(ValueError, match=r"mark.svg.*symbolic link"):
        ui.Theme.load(directory)


def test_scripts_cannot_be_theme_assets(directory: Path) -> None:
    assets = directory / "assets"
    assets.mkdir()
    (assets / "extra.js").touch()
    with pytest.raises(ValueError, match=r"extra.js.*refused"):
        ui.Theme.load(directory)


@pytest.mark.parametrize(
    "css",
    [
        '@import "local.css";',
        '.example { background: url("//example.test/mark.png") }',
        '.example { background: url("assets/missing.png") }',
    ],
)
def test_directory_theme_checks_css_before_use(directory: Path, css: str) -> None:
    (directory / "ledger.css").write_text(css)
    with pytest.raises(ValueError, match=r"ledger.css"):
        ui.Theme.load(directory)
