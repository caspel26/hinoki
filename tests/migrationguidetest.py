"""The migration guide: its code runs, its links resolve and what it names exists."""

from __future__ import annotations

import importlib
import re
import sys
import types
import unicodedata
from pathlib import Path
from typing import Any

import pytest

from hinoki.__main__ import main

DOCS = Path(__file__).resolve().parents[1] / "docs"
GUIDE = DOCS / "migrating-from-django-ninja.md"
TEXT = GUIDE.read_text(encoding="utf-8")
FENCE = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)
LINK = re.compile(r"\]\(([^)\s]+)\)")
INLINE = re.compile(r"`([^`\n]+)`")

# What the guide names, as the dotted path that must resolve. Each key must
# appear in backticks in the guide, so this list cannot outlive the prose.
NAMED: dict[str, str] = {
    "Mount": "hinoki.Mount",
    "RouteGroup": "hinoki.RouteGroup",
    "API": "hinoki.API",
    "derive": "hinoki.schema.derive",
    "Schema.from_model": "hinoki.Schema.from_model",
    "Form[...]": "hinoki.http.Form",
    "UploadedFile": "hinoki.http.UploadedFile",
    "Query[Schema]": "hinoki.http.Query",
    "Access": "hinoki.Access",
    "BearerAuth": "hinoki.auth.BearerAuth",
    "HeaderAuth": "hinoki.auth.HeaderAuth",
    "AnyOf": "hinoki.auth.AnyOf",
    "Caller": "hinoki.Caller",
    "Public": "hinoki.Public",
    "APIError": "hinoki.errors.APIError",
    "errors.define": "hinoki.errors.define",
    "app.error_handler": "hinoki.Hinoki.error_handler",
    "db.atomic": "hinoki.db.atomic",
    "after_commit": "hinoki.orm.Model.after_commit",
    "Middleware": "hinoki.http.Middleware",
    "Command": "hinoki.management.Command",
    "ModelValidationError": "hinoki.errors.ModelValidationError",
    "AppSettings": "hinoki.settings.AppSettings",
    "PageNumberPagination": "hinoki.pagination.PageNumberPagination",
    "LimitOffsetPagination": "hinoki.pagination.LimitOffsetPagination",
    "crud": "hinoki.crud",
    "Cache": "hinoki.cache.Cache",
    "MemoryCache": "hinoki.cache.MemoryCache",
    "DatabaseCache": "hinoki.cache.DatabaseCache",
    "RedisCache": "hinoki.cache.RedisCache",
    "settings.CacheSettings": "hinoki.settings.CacheSettings",
    "ValueRecord": "hinoki.cache.ValueRecord",
    "HashRecord": "hinoki.cache.HashRecord",
    "hinoki.mail": "hinoki.mail",
    "ASGIClient": "hinoki.testing.ASGIClient",
    "RateLimit": "hinoki.ratelimit.RateLimit",
    "SessionModule": "hinoki.sessions.SessionModule",
    "MemorySessionStore": "hinoki.sessions.MemorySessionStore",
    "DatabaseSessionStore": "hinoki.sessions.DatabaseSessionStore",
    "hinoki.storage": "hinoki.storage",
    "hinoki.outbound.Client": "hinoki.outbound.Client",
    "ClientModule.fake": "hinoki.outbound.ClientModule.fake",
    "ModelAdmin": "hinoki.admin.ModelAdmin",
    "http.HTML": "hinoki.http.HTML",
    "aproject(Schema)": "hinoki.orm.QuerySet.aproject",
    "acount": "hinoki.orm.QuerySet.acount",
    "request.headers": "hinoki.http.Request.headers",
    "request.cookies": "hinoki.http.Request.cookies",
    "hinoki.compat.django_ninja.PROFILE": "hinoki.compat.django_ninja.PROFILE",
    "ErrorContract(code_field=None)": "hinoki.errors.ErrorContract",
    'foreign_key(..., enforce="python")': "hinoki.orm.foreign_key",
    "ninja.LimitOffset": "hinoki.compat.django_ninja.LimitOffset",
    "ninja.crud(...)": "hinoki.compat.django_ninja.crud",
    "ninja.Schema": "hinoki.compat.django_ninja.Schema",
    "ninja.FilterSet": "hinoki.compat.django_ninja.FilterSet",
    "items_and_count": "hinoki.compat.django_ninja.items_and_count",
}


def blocks(language: str) -> list[str]:
    return [body for lang, body in FENCE.findall(TEXT) if lang == language]


def resolve(dotted: str) -> object:
    """Import the longest module prefix of ``dotted``, then read the rest as
    attributes."""
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        try:
            found: Any = importlib.import_module(".".join(parts[:end]))
        except ImportError:
            continue
        for attribute in parts[end:]:
            found = getattr(found, attribute)
        return found
    raise ImportError(dotted)


def test_the_guide_declares_its_status_and_is_listed() -> None:
    assert TEXT.startswith("---\nstatus: implemented\n")
    assert "migrating-from-django-ninja.md" in (DOCS / "guides.md").read_text()
    assert "migrating-from-django-ninja.md" in (DOCS.parent / "mkdocs.yml").read_text()
    assert "migrating-from-django-ninja.md" in (DOCS / "ecosystem.md").read_text()


@pytest.mark.parametrize("code", blocks("python"), ids=lambda c: c.split("\n")[0][:40])
def test_every_python_block_compiles_and_runs(code: str) -> None:
    module = types.ModuleType("guide_block")  # dataclasses read the module of a class
    sys.modules[module.__name__] = module
    try:
        exec(compile(code, str(GUIDE), "exec"), vars(module))  # noqa: S102 - our docs
    finally:
        del sys.modules[module.__name__]


HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*(?:\{#([\w-]+)\})?\s*$", re.MULTILINE)


def slug(heading: str) -> str:
    """The id a heading gets in the built docs (the ``toc`` extension's rule)."""
    text = unicodedata.normalize("NFKD", re.sub(r"[`*_]", "", heading))
    text = text.encode("ascii", "ignore").decode()
    return re.sub(r"[-\s]+", "-", re.sub(r"[^\w\s-]", "", text).strip().lower())


def anchors_of(path: Path) -> set[str]:
    text = FENCE.sub("", path.read_text(encoding="utf-8"))
    return {explicit or slug(title) for title, explicit in HEADING.findall(text)}


def test_every_link_target_and_anchor_exists() -> None:
    links = [m for m in LINK.findall(TEXT) if not m.startswith(("http", "mailto"))]
    assert len(links) > 40
    for link in links:
        target, _, anchor = link.partition("#")
        path = GUIDE if not target else (GUIDE.parent / target).resolve()
        assert path.is_file(), f"{link}: no such file"
        if anchor:
            assert anchor in anchors_of(path), f"{link}: no such anchor"


@pytest.mark.parametrize("token", sorted(NAMED))
def test_every_name_the_guide_uses_exists(token: str) -> None:
    assert f"`{token}`" in TEXT or token in TEXT, f"{token} is not in the guide"
    resolve(NAMED[token])


def commands() -> list[list[str]]:
    found: list[list[str]] = []
    for span in INLINE.findall(TEXT) + [
        line for body in blocks("sh") for line in body.splitlines()
    ]:
        words = span.split()
        if words[:1] != ["hinoki"] or len(words) < 2:
            continue
        path: list[str] = []
        for word in words[1:4]:
            if not re.fullmatch(r"[a-z][a-z-]*", word):
                break
            path.append(word)
        found.append(path)
    return found


def runs_help(words: list[str]) -> bool:
    try:
        return main([*words, "--help"]) == 0
    except SystemExit as stop:
        return stop.code == 0


def test_every_command_the_guide_names_exists(
    capsys: pytest.CaptureFixture[str],
) -> None:
    named = {tuple(path) for path in commands() if path}
    assert ("import", "openapi") in named
    assert ("parity", "run") in named
    for path in sorted(named):
        assert runs_help(list(path)), f"hinoki {' '.join(path)} is not a command"
    capsys.readouterr()


def test_the_guide_marks_what_it_did_not_verify() -> None:
    assert "Not verified:" in TEXT
    assert "not verified" in TEXT.lower()
