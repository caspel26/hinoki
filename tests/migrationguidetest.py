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
    "hinoki.http.clients.HTTPClient": "hinoki.http.clients.HTTPClient",
    "HTTPClient.fake": "hinoki.http.clients.HTTPClient.fake",
    "ModelAdmin": "hinoki.admin.ModelAdmin",
    "http.HTML": "hinoki.http.HTML",
    "aproject(Schema)": "hinoki.orm.QuerySet.aproject",
    "acount": "hinoki.orm.QuerySet.acount",
    "request.headers": "hinoki.http.Request.headers",
    "request.cookies": "hinoki.http.Request.cookies",
    "hinoki.porting.django_ninja.PROFILE": "hinoki.porting.django_ninja.PROFILE",
    "ErrorContract(code_field=None)": "hinoki.errors.ErrorContract",
    'foreign_key(..., enforce="python")': "hinoki.orm.foreign_key",
    "ninja.LimitOffset": "hinoki.porting.django_ninja.LimitOffset",
    "ninja.crud(...)": "hinoki.porting.django_ninja.crud",
    "ninja.Schema": "hinoki.porting.django_ninja.Schema",
    "ninja.FilterSet": "hinoki.porting.django_ninja.FilterSet",
    "items_and_count": "hinoki.porting.django_ninja.items_and_count",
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


# A block whose first line is `# notes/<path>.py` is a file of the walk-through.
FILE = re.compile(r"# (notes/[\w/]+)\.py\n")


def files() -> list[tuple[str, str]]:
    """The walk-through's files as (dotted module, code), in page order."""
    found = [(FILE.match(code), code) for code in blocks("python")]
    return [(m.group(1).replace("/", "."), code) for m, code in found if m]


def loose() -> list[str]:
    return [code for code in blocks("python") if not FILE.match(code)]


def execute(name: str, code: str) -> None:
    module = types.ModuleType(name)  # dataclasses read the module of a class
    sys.modules[name] = module
    exec(compile(code, str(GUIDE), "exec"), vars(module))  # noqa: S102 - our docs


@pytest.mark.parametrize("code", loose(), ids=lambda c: c.split("\n")[0][:40])
def test_every_loose_python_block_compiles_and_runs(code: str) -> None:
    try:
        execute("guide_block", code)
    finally:
        sys.modules.pop("guide_block", None)


def test_the_walk_through_files_run_together() -> None:
    """The files import each other as a project would, so run them in order."""
    names = [name for name, _ in files()]
    assert names[:2] == ["notes.settings", "notes.apps.legacy.models"]
    assert {"notes.security", "notes.api", "notes.routes"} <= set(names)
    parents = {"notes", "notes.apps", "notes.apps.legacy"}
    try:
        for parent in sorted(parents):
            package = types.ModuleType(parent)
            package.__path__ = []
            sys.modules[parent] = package
        for name, code in files():
            execute(name, code)
        routes = sys.modules["notes.routes"].routes
        assert len(routes) == 4
    finally:
        for name in [n for n, _ in files()] + sorted(parents):
            sys.modules.pop(name, None)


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
