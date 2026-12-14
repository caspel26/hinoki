"""Consistent, sanitized CLI app-load error reporting across commands."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hinoki import __main__ as cli_main
from hinoki import serve
from hinoki.cli import migrations as projectmigrations
from hinoki.errors import RegistrationError
from hinoki.project import ProjectError, ProjectManifest


def _manifest(root: Path) -> ProjectManifest:
    path = root / "hinoki.toml"
    path.touch()
    return ProjectManifest(path, "sample.main:app", ())


@pytest.mark.parametrize(
    ("error", "expected_kind", "expected_snippet"),
    [
        (
            RegistrationError("Entry: no way to set required columns ['id']"),
            "RegistrationError",
            "Entry: no way to set required columns ['id']",
        ),
        (
            ProjectError("apps.billing: missing models"),
            "ProjectError",
            "apps.billing: missing models",
        ),
        (
            ValueError("bad target\nsecond line"),
            "ValueError",
            "bad target second line",
        ),
        (
            TypeError("sample.main:app is not a Hinoki"),
            "TypeError",
            "sample.main:app is not a Hinoki",
        ),
        (
            ImportError("cannot import name 'app' from 'sample.main'"),
            "ImportError",
            "cannot import name 'app' from 'sample.main'",
        ),
    ],
)
def test_migrations_load_error_shows_framework_message_and_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException,
    expected_kind: str,
    expected_snippet: str,
) -> None:
    def fail(_target: str) -> object:
        raise error

    monkeypatch.delenv(projectmigrations.URL_VARIABLE, raising=False)
    monkeypatch.setattr(projectmigrations, "build_app", fail)
    args = argparse.Namespace(database=None)

    with pytest.raises(projectmigrations.DatabaseResolutionError) as exc_info:
        projectmigrations.migration_database(args, _manifest(tmp_path))

    message = str(exc_info.value)
    assert f"({expected_kind}: {expected_snippet})" in message
    assert "\n" not in message
    assert "--database or HINOKI_DATABASE_URL" in message


def test_migrations_load_error_sanitizes_secrets_and_caps_length(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_msg = (
        "bad config postgres://alice:supersecret@db.internal/app?sslmode=require "
        "token=tok_live_999 Bearer jwt_secret_123 " + ("x" * 400)
    )

    def fail(_target: str) -> object:
        raise ValueError(secret_msg)

    monkeypatch.delenv(projectmigrations.URL_VARIABLE, raising=False)
    monkeypatch.setattr(projectmigrations, "build_app", fail)
    args = argparse.Namespace(database=None)

    with pytest.raises(projectmigrations.DatabaseResolutionError) as exc_info:
        projectmigrations.migration_database(args, _manifest(tmp_path))

    message = str(exc_info.value)
    assert "supersecret" not in message
    assert "tok_live_999" not in message
    assert "jwt_secret_123" not in message
    assert "postgres://***@db.internal/app?..." in message
    assert "..." in message
    assert "\n" not in message


@pytest.mark.parametrize(
    ("command", "patch_target"),
    [
        (["check", "sample.main:app"], "hinoki.cli.check.build_app"),
        (["routes", "sample.main:app"], "hinoki.cli.routes.build_app"),
        (["openapi", "sample.main:app"], "hinoki.cli.openapi.build_app"),
    ],
)
def test_cli_app_commands_format_and_sanitize_load_errors(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    patch_target: str,
) -> None:
    def fail(_target: str) -> object:
        raise RegistrationError(
            "bad config\npostgres://u:pw123@host/db password=topsecret"
        )

    monkeypatch.setattr(patch_target, fail)
    code = cli_main.main(command)
    err = capsys.readouterr().err

    assert code == 2
    assert "RegistrationError:" in err
    assert "pw123" not in err
    assert "topsecret" not in err
    assert "postgres://***@host/db" in err
    assert len(err.strip().splitlines()) == 1


def test_doctor_and_serve_share_framework_error_formatting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    def fail_value(_target: str) -> object:
        raise ValueError("invalid url postgres://u:pw123@host/db\nnext line")

    monkeypatch.setattr("hinoki.cli.doctor.build_app", fail_value)
    code = cli_main.main(["doctor", "sample.main:app", "--format", "json"])
    out = capsys.readouterr().out
    assert code == 2
    assert "ValueError: invalid url postgres://***@host/db next line" in out
    assert "pw123" not in out

    monkeypatch.setattr(
        serve,
        "import_target",
        lambda _target: (_ for _ in ()).throw(
            RegistrationError("broken route\nsecret=shh")
        ),
    )
    with pytest.raises(SystemExit) as exc_info:
        serve.load_target("sample.main:app")
    text = str(exc_info.value)
    assert "RegistrationError: broken route secret=***" in text
    assert "shh" not in text
    assert "\n" not in text
