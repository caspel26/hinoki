"""``hinoki check --suggest`` and ``--fix``."""

import gc
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki.__main__ import main
from hinoki.cli import check, checkfix
from hinoki.rules import Diagnostic

PACKAGE = "checkfixproj"
MODELS = (
    "from hinoki.orm import Model, field\n\n\n"
    "class Note(Model):\n"
    "    id: int = field(primary_key=True)\n"
    "    title: str = field(max_length=40)\n\n\n"
    "class Tag(Model, abstract=False):\n"
    "    id: int = field(primary_key=True)\n"
)


def forget_package() -> None:
    """Drop the package and collect its classes: a model stays registered
    until the collector frees it, and a stale twin makes a header ambiguous."""
    for name in [m for m in sys.modules if m.startswith(PACKAGE)]:
        del sys.modules[name]
    gc.collect()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "models.py").write_text(MODELS)
    (package / "main.py").write_text(
        "from hinoki import Hinoki\n"
        "from hinoki.rules import Models, RuleSet\n\n"
        "app = Hinoki(rules=RuleSet(Models.require_explicit_table("
        f'match="{PACKAGE}.*")))\n'
    )
    (tmp_path / "hinoki.toml").write_text(
        f'[project]\napplication = "{PACKAGE}.main:app"\n\n'
        f'[[apps]]\nname = "{PACKAGE}"\nmodels = "{PACKAGE}.models"\n'
        f'migrations = "{PACKAGE}.migrations"\nrequires = []\n'
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    forget_package()


def test_suggest_prints_the_diff_and_writes_nothing(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    models = project / PACKAGE / "models.py"
    assert main(["check", "--suggest"]) == 1
    out = capsys.readouterr().out
    assert f"--- a/{PACKAGE}/models.py" in out
    assert f"+++ b/{PACKAGE}/models.py" in out
    assert (
        '-class Note(Model):\n+class Note(Model, table="checkfixproj_notes"):\n' in out
    )
    assert '+class Tag(Model, abstract=False, table="checkfixproj_tags"):\n' in out
    assert models.read_text() == MODELS


def test_fix_writes_once_and_a_second_run_is_a_no_op(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    models = project / PACKAGE / "models.py"
    assert main(["check", "--fix"]) == 0
    fixed = models.read_text()
    assert 'class Note(Model, table="checkfixproj_notes"):' in fixed
    assert 'class Tag(Model, abstract=False, table="checkfixproj_tags"):' in fixed
    assert "fixed 2 violation(s)" in capsys.readouterr().err
    forget_package()
    assert main(["check", "--fix"]) == 0
    assert models.read_text() == fixed
    assert "fixed" not in capsys.readouterr().err


def test_fix_refuses_a_header_it_cannot_edit_unambiguously(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    models = project / PACKAGE / "models.py"
    text = MODELS.replace("class Tag(Model, abstract=False)", "class Tag(Model, **{})")
    models.write_text(text)
    assert main(["check", "--fix"]) == 1
    assert "not fixed: " in capsys.readouterr().err
    assert 'class Note(Model, table="checkfixproj_notes"):' in models.read_text()
    assert "class Tag(Model, **{}):" in models.read_text()


def test_fix_refuses_a_file_that_changed_since_the_rules_ran(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    models = project / PACKAGE / "models.py"
    real = checkfix.plan_fixes

    def plan_then_edit(diagnostics: list[Diagnostic]) -> checkfix.Plan:
        plan = real(diagnostics)
        models.write_text(MODELS + "# edited\n")
        return plan

    monkeypatch.setattr(check, "plan_fixes", plan_then_edit)
    assert main(["check", "--fix"]) == 1
    assert "changed since the rules ran" in capsys.readouterr().err
    assert models.read_text() == MODELS + "# edited\n"


def test_suggest_and_fix_exclude_each_other() -> None:
    with pytest.raises(SystemExit):
        main(["check", "--suggest", "--fix"])
