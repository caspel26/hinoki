"""Start-up rules see the models of every app in hinoki.toml, imported or not."""

import importlib
from pathlib import Path

import pytest

from hinoki.errors import RegistrationError

MANIFEST = """\
[project]
application = "{name}.main:app"

[[apps]]
name = "things"
models = "{name}.models"
migrations = "{name}.migrations"
requires = []
"""
MAIN = """\
from hinoki import Hinoki, rules

app = Hinoki(rules=rules.RuleSet(rules.Models.require_explicit_table(match="{name}.*")))
"""
MODELS = """\
from hinoki.orm import Model, pk


class Thing(Model{table}):
    id: int = pk(default=1)
"""


def project(root: Path, name: str, table: str) -> None:
    package = root / name
    (package / "migrations").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "migrations" / "__init__.py").write_text("")
    (package / "main.py").write_text(MAIN.format(name=name))
    (package / "models.py").write_text(MODELS.format(table=table))
    (root / "hinoki.toml").write_text(MANIFEST.format(name=name))


def test_a_model_nothing_imports_is_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path, "unimported_clean", ', table="unimported_clean_thing"')
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module("unimported_clean.main").app.enforce()


def test_its_violations_refuse_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path, "unimported_broken", "")
    monkeypatch.syspath_prepend(str(tmp_path))
    app = importlib.import_module("unimported_broken.main").app
    with pytest.raises(RegistrationError, match="Thing uses the derived table name"):
        app.enforce()


@pytest.mark.parametrize(
    ("package", "body"),
    [
        ("unimported_missing", "import not_installed\n"),
        ("unimported_raising", "raise RuntimeError('boom')\n"),
        ("unimported_syntax", "def (\n"),
    ],
)
def test_a_broken_models_module_only_warns_when_rules_are_not_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    package: str,
    body: str,
) -> None:
    project(tmp_path, package, f', table="{package}_thing"')
    (tmp_path / package / "models.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    app = importlib.import_module(f"{package}.main").app
    with pytest.raises(RegistrationError, match="cannot import models"):
        app.enforce()
    app.enforce_rules = False
    app.enforce()
    assert "cannot import models" in caplog.text


def test_start_up_does_not_need_the_source_of_a_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path, "unimported_built", ', table="unimported_built_thing"')
    with (tmp_path / "unimported_built" / "models.py").open("a") as source:
        source.write(
            "\nimport types\n\nBuilt = types.new_class(\n"
            '    "Built",\n    (Model,),\n    {"table": "unimported_built_other"},\n'
            "    lambda body: body.update(\n"
            '        __module__=__name__, __annotations__={"id": int},\n'
            "        id=pk(default=1)\n"
            "    ),\n)\n"
        )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.import_module("unimported_built.main").app.enforce()
