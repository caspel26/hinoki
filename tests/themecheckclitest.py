"""``hinoki check --theme PATH`` and the configured theme in ``hinoki check``:
every problem with its file, line and column, and a source snippet."""

import sys
import weakref
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki.__main__ import main
from hinoki.scaffold import create
from hinoki.ui import templates as ui_templates

MANIFEST = """[theme]
name = "ledger"
label = "Ledger"
contract = 1
css = ["theme.css"]

[tokens.light]
accent = "#0f5132"
"""


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_templates, "PREPARED", weakref.WeakSet())


@pytest.fixture
def theme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "ledger"
    (root / "components").mkdir(parents=True)
    (root / "theme.toml").write_text(MANIFEST, encoding="utf-8")
    (root / "theme.css").write_text(
        ".hn-main { color: var(--hn-accent) }\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)  # no hinoki.toml: --theme needs no project
    return root


def component(root: Path, name: str, source: str) -> None:
    (root / "components" / f"{name}.html").write_text(source, encoding="utf-8")


def test_a_good_theme_passes_without_a_project(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    component(theme, "Pill", '<a href="{{ href }}">{{ label }}</a>')
    assert main(["check", "--theme", str(theme)]) == 0
    captured = capsys.readouterr()
    assert "error" not in captured.err
    assert "theme ledger" in captured.out


def test_a_template_problem_has_its_position_and_a_snippet(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    component(theme, "Pill", "<p>{% if x %}\n<b>{{ label }}</b>\n")
    assert main(["check", "--theme", "ledger"]) == 2
    err = capsys.readouterr().err
    assert (
        "error: theme ledger: components/Pill.html:1:7: {% if %} opened here is "
        "never closed; add {% endif %}"
    ) in err
    assert "    1 | <p>{% if x %}\n      |       ^" in err


def test_every_template_problem_is_listed(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    component(theme, "Other", "<p>{% iff x %}</p>\n")
    component(theme, "Pill", "<p>{% if x %}\n")
    assert main(["check", "--theme", str(theme)]) == 2
    err = capsys.readouterr().err
    assert "components/Other.html:1:7: unknown tag {% iff x %}; did you mean" in err
    assert "components/Pill.html:1:7: {% if %} opened here is never closed" in err


def test_an_override_reading_a_name_outside_its_contract_is_placed(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    component(theme, "AdminSidebar", "<nav>\n<small>{{ taglin }}</small></nav>")
    assert main(["check", "--theme", str(theme)]) == 2
    err = capsys.readouterr().err
    assert (
        "error: theme ledger: components/AdminSidebar.html:2:11: 'taglin' is not a "
        "value of AdminSidebar (contract 1); did you mean 'tagline'?"
    ) in err
    assert "    2 | <small>{{ taglin }}</small></nav>\n      |           ^" in err


def test_a_manifest_problem_names_its_line(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = theme / "theme.toml"
    typo = MANIFEST.replace("contract = 1\n", 'contract = 1\nlable = "x"\n')
    manifest.write_text(typo)
    assert main(["check", "--theme", str(theme)]) == 2
    err = capsys.readouterr().err
    assert "error: theme ledger: theme.toml:5:1: unknown key lable" in err
    assert "did you mean label?" in err
    assert '    5 | lable = "x"' in err


def test_a_token_value_problem_names_its_line(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = theme / "theme.toml"
    manifest.write_text(MANIFEST.replace('"#0f5132"', '"red; color: blue"'))
    assert main(["check", "--theme", str(theme)]) == 2
    err = capsys.readouterr().err
    assert "theme.toml:8:1: tokens.light.accent: unsafe CSS token value" in err


def test_a_stylesheet_problem_names_its_line(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (theme / "theme.css").write_text('.a { color: red }\n@import "x.css";\n')
    assert main(["check", "--theme", str(theme)]) == 2
    err = capsys.readouterr().err
    assert "error: theme ledger: theme.css:2:1: @import is refused" in err
    assert '    2 | @import "x.css";' in err


def test_a_cross_origin_url_names_its_column(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (theme / "theme.css").write_text(
        '.a { background: url("https://cdn.example/a.png") }\n'
    )
    assert main(["check", "--theme", str(theme)]) == 2
    assert "theme.css:1:22: cross-origin URLs are refused" in capsys.readouterr().err


def test_an_unread_unknown_token_is_a_warning(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = theme / "theme.toml"
    manifest.write_text(MANIFEST + 'acent = "#0f5132"\n')
    assert main(["check", "--theme", str(theme)]) == 0
    err = capsys.readouterr().err
    assert (
        "warning: theme ledger: theme.toml:9:1: 'acent' is not a token Hinoki or "
        "this theme's CSS reads; did you mean 'accent'?"
    ) in err


def test_a_token_the_theme_css_reads_is_no_warning(
    theme: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (theme / "theme.toml").write_text(MANIFEST + 'brand = "#0f5132"\n')
    (theme / "theme.css").write_text(".a { color: var(--hn-brand) }\n")
    assert main(["check", "--theme", str(theme)]) == 0
    assert "warning" not in capsys.readouterr().err


def test_a_missing_theme_directory_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["check", "--theme", "nowhere"]) == 2
    assert "nowhere/theme.toml" in capsys.readouterr().err


# -- the configured theme ------------------------------------------------------------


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


def configured_theme(project: Path) -> Path:
    root = project / "themes" / "ledger"
    (root / "components").mkdir(parents=True)
    (root / "theme.toml").write_text(MANIFEST, encoding="utf-8")
    (root / "theme.css").write_text(".hn-main { color: var(--hn-accent) }\n")
    manifest = project / "hinoki.toml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + '\n[ui]\ntheme = "themes/ledger"\n',
        encoding="utf-8",
    )
    return root


def test_check_reports_the_configured_theme(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configured_theme(project)
    component(root, "Pill", "<p>{% if x %}\n")
    assert main(["check"]) == 2
    err = capsys.readouterr().err
    assert "themes/ledger/components/Pill.html:1:7: {% if %} opened here" in err
    assert "    1 | <p>{% if x %}" in err


def test_check_reports_a_configured_override_outside_its_contract(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configured_theme(project)
    component(root, "AdminSidebar", "<nav>{{ taglin }}</nav>")
    assert main(["check"]) == 2
    err = capsys.readouterr().err
    assert "themes/ledger/components/AdminSidebar.html:1:9: 'taglin'" in err


def test_check_passes_a_good_configured_theme(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = configured_theme(project)
    component(root, "Pill", '<a href="{{ href }}">{{ label }}</a>')
    assert main(["check"]) != 2
    assert "error:" not in capsys.readouterr().err


def test_check_reports_an_included_renderers_override_directory(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    overrides = project / "overrides" / "components"
    overrides.mkdir(parents=True)
    (overrides / "Card.html").write_text("<div>\n{% for x %}</div>\n")
    (project / "sample" / "custom.py").write_text(
        "from hinoki import Hinoki, ui\n\n"
        "app = Hinoki()\n"
        'app.include(ui.PageRenderer(templates="overrides"))\n',
        encoding="utf-8",
    )
    assert main(["check", "sample.custom:app"]) == 2
    err = capsys.readouterr().err
    assert "error: overrides/components/Card.html:2:" in err
    assert "    2 | {% for x %}</div>" in err
