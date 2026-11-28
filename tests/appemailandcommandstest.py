"""``email_templates`` and ``commands`` auto-import from ``hinoki.toml``."""

import importlib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki.mail import EmailModule
from hinoki.project import (
    ProjectError,
    load_manifest,
    manifest_commands,
    manifest_email_templates,
)

PACKAGE = "manifestec"

MESSAGES = """from pathlib import Path
from hinoki import Schema, mail


class Payload(Schema):
    name: str


single = mail.Template(
    name="proj_single",
    subject="S {{ name }}",
    html="<p>{{ name }}</p>",
    context=Payload,
)
first = mail.Template(
    name="proj_first",
    subject="F {{ name }}",
    html="<p>{{ name }}</p>",
    context=Payload,
)
second = mail.Template(
    name="proj_second",
    subject="S2 {{ name }}",
    html="<p>{{ name }}</p>",
    context=Payload,
)
pair = (first, second)
file_only = mail.Template.file(Path("does_not_exist_yet.toml"), context=Payload)
not_template = object()
mixed = [single, object()]
"""

APP_MESSAGES = """from hinoki import Schema, mail


class Payload(Schema):
    name: str


def make_templates(prefix: str) -> list[mail.Template[Payload]]:
    return [
        mail.Template(
            name=f"{prefix}_tpl",
            subject="App {{ name }}",
            html="<p>{{ name }}</p>",
            context=Payload,
        )
    ]
"""

COMMANDS = """from hinoki.management import Command


class ProjSingle(Command):
    name = "proj-single"


class ProjFirst(Command):
    name = "proj-first"


class ProjSecond(Command):
    name = "proj-second"


class Clashing(Command):
    name = "proj-single"


single = ProjSingle
pair = [ProjFirst(), ProjSecond]
not_command = object()
"""

APP_COMMANDS = """from hinoki.management import Command


class BaseCmd(Command):
    name = "base-cmd"


class DepCmd(Command):
    name = "dep-cmd"
"""

APP_MODULE = """from hinoki import Hinoki, settings
from hinoki.settings import EmailBackend, EmailSettings


class AppCfg(settings.AppSettings):
    email: EmailSettings


def build_app(*, email_templates=None, commands=None) -> Hinoki:
    cfg = AppCfg(
        email=EmailSettings(
            backend=EmailBackend.MEMORY, default_sender="noreply@example.com"
        )
    )
    return Hinoki(settings=cfg, email_templates=email_templates, commands=commands)
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    package = tmp_path / PACKAGE
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "messages.py").write_text(MESSAGES, encoding="utf-8")
    (package / "cmds.py").write_text(COMMANDS, encoding="utf-8")
    (package / "app.py").write_text(APP_MODULE, encoding="utf-8")

    apps = package / "apps"
    apps.mkdir()
    (apps / "__init__.py").write_text("", encoding="utf-8")
    for app_name in ("core", "billing"):
        app_dir = apps / app_name
        app_dir.mkdir()
        (app_dir / "__init__.py").write_text("", encoding="utf-8")
        (app_dir / "messages.py").write_text(
            APP_MESSAGES
            + f'\ntemplates = make_templates("{app_name}")\nnot_tpl = 123\n',
            encoding="utf-8",
        )
        cmd_class = "BaseCmd" if app_name == "core" else "DepCmd"
        (app_dir / "cmds.py").write_text(
            APP_COMMANDS + f"\ncommands = [{cmd_class}]\nbad_cmd = 123\n",
            encoding="utf-8",
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    yield tmp_path
    for module in [m for m in sys.modules if m.split(".")[0] == PACKAGE]:
        del sys.modules[module]


def write_manifest(project: Path, body: str) -> None:
    (project / "hinoki.toml").write_text(
        f'[project]\napplication = "{PACKAGE}.app:app"\n{body}',
        encoding="utf-8",
    )


def test_email_templates_project_single_and_tuple_and_file_not_opened(
    project: Path,
) -> None:
    write_manifest(
        project,
        f'email_templates = ["{PACKAGE}.messages:single", '
        f'"{PACKAGE}.messages:pair", "{PACKAGE}.messages:file_only"]\n',
    )

    found = manifest_email_templates(project)

    assert [tpl.name for tpl in found] == [
        "proj_single",
        "proj_first",
        "proj_second",
        "does_not_exist_yet",
    ]
    assert not found[-1].loaded


def test_email_templates_project_then_apps_in_dependency_order(
    project: Path,
) -> None:
    write_manifest(
        project,
        f'email_templates = ["{PACKAGE}.messages:single"]\n'
        '[[apps]]\nname = "billing"\nrequires = ["core"]\n'
        f'email_templates = "{PACKAGE}.apps.billing.messages:templates"\n'
        '[[apps]]\nname = "core"\n'
        f'email_templates = "{PACKAGE}.apps.core.messages:templates"\n',
    )

    found = manifest_email_templates(project)

    assert [tpl.name for tpl in found] == [
        "proj_single",
        "core_tpl",
        "billing_tpl",
    ]


def test_commands_project_then_apps_in_dependency_order(project: Path) -> None:
    write_manifest(
        project,
        f'commands = ["{PACKAGE}.cmds:single", "{PACKAGE}.cmds:pair"]\n'
        '[[apps]]\nname = "billing"\nrequires = ["core"]\n'
        f'commands = "{PACKAGE}.apps.billing.cmds:commands"\n'
        '[[apps]]\nname = "core"\n'
        f'commands = "{PACKAGE}.apps.core.cmds:commands"\n',
    )

    found = manifest_commands(project)

    names = [cmd.name for cmd in found]
    assert names == ["proj-single", "proj-first", "proj-second", "base-cmd", "dep-cmd"]


def test_hinoki_auto_imports_and_explicit_empty_overrides(project: Path) -> None:
    write_manifest(
        project,
        f'email_templates = ["{PACKAGE}.messages:single"]\n'
        f'commands = ["{PACKAGE}.cmds:single"]\n',
    )
    app_mod = importlib.import_module(f"{PACKAGE}.app")

    auto_app = app_mod.build_app()
    email_mod = next(m for m in auto_app.modules if isinstance(m, EmailModule))
    assert [tpl.name for tpl in email_mod.templates] == ["proj_single"]
    assert [cmd.name for cmd in auto_app.commands] == ["proj-single"]

    overridden = app_mod.build_app(email_templates=(), commands=())
    email_mod_empty = next(m for m in overridden.modules if isinstance(m, EmailModule))
    assert email_mod_empty.templates == ()
    assert overridden.commands == ()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("email_templates", '"pkg.mod:attr"'),
        ("email_templates", "[1]"),
        ("email_templates", '["no_attribute"]'),
        ("commands", '"pkg.mod:attr"'),
        ("commands", "[1]"),
        ("commands", '["no_attribute"]'),
    ],
)
def test_invalid_project_target_list_rejected(
    project: Path, key: str, value: str
) -> None:
    write_manifest(project, f"{key} = {value}\n")

    with pytest.raises(ProjectError, match=f"project.{key} must be a list"):
        load_manifest()


@pytest.mark.parametrize("key", ["email_templates", "commands"])
@pytest.mark.parametrize("bad", ['"no_attribute"', "false", "0"])
def test_invalid_app_target_rejected(project: Path, key: str, bad: str) -> None:
    write_manifest(project, f'[[apps]]\nname = "core"\n{key} = {bad}\n')

    with pytest.raises(ProjectError, match=f"app 'core' {key} must be"):
        load_manifest()


@pytest.mark.parametrize(
    ("body", "loader", "message"),
    [
        (
            'email_templates = ["nope.mod:x"]\n',
            manifest_email_templates,
            "cannot load the email_templates nope.mod:x",
        ),
        (
            f'email_templates = ["{PACKAGE}.messages:missing"]\n',
            manifest_email_templates,
            "cannot load the email_templates",
        ),
        (
            f'email_templates = ["{PACKAGE}.messages:not_template"]\n',
            manifest_email_templates,
            "must be a hinoki.mail.Template",
        ),
        (
            f'email_templates = ["{PACKAGE}.messages:mixed"]\n',
            manifest_email_templates,
            "must be a hinoki.mail.Template",
        ),
        (
            '[[apps]]\nname = "core"\n'
            f'email_templates = "{PACKAGE}.apps.core.messages:not_tpl"\n',
            manifest_email_templates,
            "email_templates of app 'core'",
        ),
        (
            'commands = ["nope.mod:x"]\n',
            manifest_commands,
            "cannot load the commands nope.mod:x",
        ),
        (
            f'commands = ["{PACKAGE}.cmds:missing"]\n',
            manifest_commands,
            "cannot load the commands",
        ),
        (
            f'commands = ["{PACKAGE}.cmds:not_command"]\n',
            manifest_commands,
            "must inherit from Command",
        ),
        (
            f'commands = ["{PACKAGE}.cmds:single", "{PACKAGE}.cmds:Clashing"]\n',
            manifest_commands,
            "duplicate management command 'proj-single'",
        ),
        (
            f'[[apps]]\nname = "core"\ncommands = "{PACKAGE}.apps.core.cmds:bad_cmd"\n',
            manifest_commands,
            "commands of app 'core'",
        ),
    ],
)
def test_unusable_email_or_command_target_raises_project_error(
    project: Path,
    body: str,
    loader: object,
    message: str,
) -> None:
    write_manifest(project, body)

    with pytest.raises(ProjectError, match=message):
        loader(project)  # type: ignore[operator]
