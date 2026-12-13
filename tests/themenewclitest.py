"""``hinoki theme new NAME --from THEME | --blank``: a theme directory that
``hinoki check --theme`` accepts as written."""

import re
import sys
import tomllib
import types
import weakref
from pathlib import Path

import pytest

from hinoki import ui
from hinoki.__main__ import main
from hinoki.ui import components as ui_components
from hinoki.ui import templates as ui_templates
from hinoki.ui import theme_sources
from hinoki.ui.contexts import SHAPES


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())
    # As in `hinoki check --theme`, no application is imported: a ui.Component
    # another test module defines (a Panel) would meet the copied Panel.html.
    found = ui_components.subclasses
    monkeypatch.setattr(
        ui_components,
        "subclasses",
        lambda root: (c for c in found(root) if c.__module__.startswith("hinoki.")),
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def manifest(root: Path) -> dict[str, object]:
    return tomllib.loads((root / "theme.toml").read_text(encoding="utf-8"))


def test_from_a_built_in_theme_copies_its_tokens_and_every_component(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["theme", "new", "ledger", "--from", "paper"]) == 0
    root = workspace / "ledger"
    data = manifest(root)
    assert data["theme"] == {
        "name": "ledger",
        "label": "Ledger",
        "contract": 1,
        "extends": "paper",
        "css": ["theme.css"],
    }
    paper = ui.THEMES["paper"]
    tokens = data["tokens"]
    assert isinstance(tokens, dict)
    assert tokens["light"] == paper.light
    assert tokens["dark"] == paper.dark
    assert {k: v for k, v in tokens.items() if k not in {"light", "dark"}} == (
        paper.fixed
    )
    names = {path.stem for path in (root / "components").glob("*.html")}
    assert names == set(SHAPES)
    shell = (root / "components" / "AdminShell.html").read_text(encoding="utf-8")
    assert shell.startswith("{# AdminShell, contract 1: ")
    assert (root / "assets").is_dir()
    assert "ledger" in capsys.readouterr().out
    assert main(["check", "--theme", str(root)]) == 0


def test_a_copy_renders_like_the_theme_it_came_from(workspace: Path) -> None:
    assert main(["theme", "new", "ledger", "--from", "studio"]) == 0
    page = ui.Page(ui.Section("Totals", ui.Text("All good")), title="T")
    copied = ui.PageRenderer(theme=ui.Theme.load(workspace / "ledger"))
    built_in = ui.PageRenderer(theme="studio")
    copied.prepare()
    built_in.prepare()
    # the markup is the same; the stylesheet adds theme.css, so its version differs
    assert unversioned(copied.document(page).replace("ledger", "studio")) == (
        unversioned(built_in.document(page))
    )


def unversioned(document: str) -> str:
    return re.sub(r"\?v=[0-9a-f]+", "", document)


def test_blank_writes_a_minimal_theme_that_extends_nothing(
    workspace: Path,
) -> None:
    assert main(["theme", "new", "plain", "--blank"]) == 0
    root = workspace / "plain"
    assert manifest(root) == {
        "theme": {
            "name": "plain",
            "label": "Plain",
            "contract": 1,
            "extends": "none",
            "css": ["theme.css"],
        }
    }
    css = (root / "theme.css").read_text(encoding="utf-8")
    assert ".hn-visually-hidden" in css and ".hn-skip" in css
    assert not (root / "components").exists()
    theme = ui.Theme.load(root)
    assert not theme.base_styles
    assert main(["check", "--theme", str(root)]) == 0


def test_path_chooses_where_the_theme_is_written(workspace: Path) -> None:
    assert main(["theme", "new", "ledger", "--blank", "--path", "themes/ledger"]) == 0
    assert (workspace / "themes" / "ledger" / "theme.toml").is_file()
    assert not (workspace / "ledger").exists()


def test_an_existing_path_is_refused_and_left_alone(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (workspace / "ledger").mkdir()
    (workspace / "ledger" / "keep.txt").write_text("mine")
    assert main(["theme", "new", "ledger", "--blank"]) == 2
    assert "already exists" in capsys.readouterr().err
    assert [path.name for path in (workspace / "ledger").iterdir()] == ["keep.txt"]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("Ledger", "a theme name is 1 to 40 of a-z, 0-9 and '-'"),
        ("my_theme", "a theme name is 1 to 40 of a-z, 0-9 and '-'"),
        ("x" * 41, "a theme name is 1 to 40 of a-z, 0-9 and '-'"),
        ("studio", "studio is a built-in theme"),
    ],
)
def test_an_invalid_or_built_in_name_is_refused(
    workspace: Path, capsys: pytest.CaptureFixture[str], name: str, reason: str
) -> None:
    assert main(["theme", "new", name, "--blank"]) == 2
    assert reason in capsys.readouterr().err
    assert list(workspace.iterdir()) == []


def test_an_unknown_source_theme_is_refused(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["theme", "new", "ledger", "--from", "papr"]) == 2
    assert "unknown theme 'papr'" in capsys.readouterr().err
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize(
    "arguments",
    [["theme", "new", "ledger"], ["theme", "new", "ledger", "--blank", "--from", "x"]],
)
def test_exactly_one_of_from_and_blank_is_required(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as found:
        main(arguments)
    assert found.value.code == 2


class Entry:
    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = value
        self.dist = types.SimpleNamespace(name=f"{name}-theme")


def test_from_an_installed_theme_keeps_its_own_components(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = workspace / "site" / "ledger_theme"
    (package / "components").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "theme.toml").write_text(
        '[theme]\nname = "ledger"\nlabel = "Ledger"\ncontract = 1\n'
        '[tokens.light]\naccent = "#0f5132"\n',
        encoding="utf-8",
    )
    (package / "components" / "PageHeader.html").write_text(
        '<header class="lg">{{ title }}</header>', encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(workspace / "site"))
    monkeypatch.setattr(
        theme_sources, "entry_points", lambda **_: [Entry("ledger", "ledger_theme")]
    )
    assert main(["theme", "new", "mine", "--from", "ledger"]) == 0
    root = workspace / "mine"
    data = manifest(root)
    assert isinstance(data["theme"], dict)
    assert data["theme"]["extends"] == "ledger"
    tokens = data["tokens"]
    assert isinstance(tokens, dict)
    assert tokens["light"]["accent"] == "#0f5132"
    header = (root / "components" / "PageHeader.html").read_text(encoding="utf-8")
    assert header.endswith('<header class="lg">{{ title }}</header>')
    assert "ledger_theme" not in sys.modules
    assert main(["check", "--theme", str(root)]) == 0
