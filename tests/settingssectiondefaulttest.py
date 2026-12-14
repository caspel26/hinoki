"""A group keeps the defaults its enclosing class declares; a child variable
replaces one field and the others survive, and ``hinoki settings`` says which."""

import json

import pytest

from hinoki import settings
from hinoki.__main__ import main


class Mail(settings.Settings):
    host: str = "smtp.internal.test"
    port: int = 587
    password: settings.Secret = settings.Secret("class-default-secret")
    use_tls: bool = True


class Corp(settings.Settings, prefix="CORP_"):
    mail: Mail = Mail(
        host="smtp.corp.test", password=settings.Secret("app-default-secret")
    )
    name: str = "demo"


def test_a_child_variable_replaces_one_field_and_the_others_survive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CORP_MAIL__PORT", "2525")
    loaded = Corp.load()
    assert (loaded.mail.host, loaded.mail.port) == ("smtp.corp.test", 2525)
    assert loaded.mail.password.reveal() == "app-default-secret"
    assert loaded.mail.use_tls is True


def test_without_a_variable_the_application_default_applies() -> None:
    assert Corp.load().mail.host == "smtp.corp.test"


def test_the_report_names_the_origin_and_hides_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CORP_MAIL__PORT", "2525")
    assert main(["settings", f"{__name__}:Corp", "--format", "json"]) == 0
    out = capsys.readouterr().out
    rows = {row["key"]: row for row in json.loads(out)}
    assert rows["CORP_MAIL__HOST"]["origin"] == "section default"
    assert rows["CORP_MAIL__PORT"]["origin"] == "environment"
    assert rows["CORP_MAIL__PORT"]["value"] == "2525"
    assert rows["CORP_MAIL__USE_TLS"]["origin"] == "default"
    assert rows["CORP_MAIL__PASSWORD"]["value"] == "***"
    assert "app-default-secret" not in out and "class-default-secret" not in out
