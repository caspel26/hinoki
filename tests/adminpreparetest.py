"""The admin reads its built-in components and assets when the application
starts (``Hinoki.prepare()``), never when it is created: an ``Admin`` built at
module level, with a theme, reads no file."""

from __future__ import annotations

import builtins
import dataclasses
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from hinoki import Access, Hinoki
from hinoki.admin import THEMES, Admin
from hinoki.auth import BaseAuth
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.ui.fragments import ICON_NAMES
from hinoki.ui.templates import ASSETS

SECRET = Secret("s" * 40)


class Nobody(BaseAuth[str]):
    async def authenticate(self, credentials: object) -> None:
        return None


@pytest.fixture
def no_reads(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Fail any file read until the fixture's ``undo``."""

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a file was read")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", refuse)
        patched.setattr(Path, "read_bytes", refuse)
        patched.setattr(builtins, "open", refuse)
        yield patched


def test_creating_an_admin_with_a_theme_reads_no_file(
    no_reads: pytest.MonkeyPatch,
) -> None:
    forest = dataclasses.replace(THEMES["studio"], name="forest")
    Admin(access=Access(auth=Nobody()), secret=SECRET, theme=forest)
    Admin(access=Access(auth=Nobody()), secret=SECRET, theme="paper")
    no_reads.undo()


def test_the_application_prepares_the_admin_it_includes() -> None:
    admin = Admin(access=Access(auth=Nobody()), secret=SECRET)
    app = Hinoki(
        settings=AppSettings(admin=AdminSettings(secret=SECRET)), include=[admin]
    )
    app.prepare()
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Path, "read_text", lambda *_a, **_k: "")
        patched.setattr(Path, "read_bytes", lambda *_a, **_k: b"")
        assert b"--hn-accent" in admin.templates.stylesheet()
        assert admin.digests["admin.css"]
        assert "<svg" in admin.templates.sprite


def test_the_icon_names_are_those_of_the_sprite() -> None:
    sprite = (ASSETS / "icons.svg").read_text(encoding="utf-8")
    assert sorted(re.findall(r'id="i-([a-z0-9-]+)"', sprite)) == sorted(ICON_NAMES)
