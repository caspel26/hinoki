"""Where a theme comes from: a ``ui.Theme``, a built-in name, the name of a
theme installed through the ``hinoki.themes`` entry-point group, or the path
of a theme directory.

A built-in theme or a ``Theme`` is used at once. An installed name or a path
is a ``ThemeRequest``: it is read when the application starts (``load``), a
relative path against the directory of ``hinoki.toml`` when there is one.
An installed theme is located, never imported: its entry point names a
top-level package installed as a directory, which holds ``theme.toml``.
"""

from __future__ import annotations

import dataclasses
import os
from http import HTTPStatus
from importlib.metadata import entry_points
from importlib.util import find_spec
from pathlib import Path

from hinoki import core
from hinoki.http.request import Request
from hinoki.http.response import Response
from hinoki.http.static import content_type, manifest_lookup
from hinoki.runtime.responses import HTTPError
from hinoki.ui.theme_directory import THEME_NAME, load_directory
from hinoki.ui.themes import THEMES, Theme

GROUP = "hinoki.themes"


@dataclasses.dataclass(frozen=True, slots=True)
class ThemeRequest:
    """A theme read when the application starts: an installed theme's name
    (``installed``) or a directory path; ``origin`` says where it was given."""

    value: str
    origin: str
    installed: bool = False


ThemeChoice = Theme | ThemeRequest


def installed_names() -> set[str]:
    """The names the ``hinoki.themes`` entry points declare, unchecked."""
    return {entry.name for entry in entry_points(group=GROUP)}


def unknown(value: str) -> ValueError:
    return ValueError(
        f"unknown theme {value!r}; built in: {sorted(THEMES)}, installed: "
        f"{sorted(installed_names())}; a path to a theme directory holds a '/'"
    )


def choose(value: object, origin: str) -> ThemeChoice:
    """A theme now, or the request to read one when the application starts."""
    if isinstance(value, Theme):
        value.check()
        return value
    if isinstance(value, os.PathLike):
        return ThemeRequest(os.fspath(value), origin)
    if not isinstance(value, str):
        raise TypeError(
            f"{origin}: a theme is a ui.Theme, a built-in or installed theme's "
            f"name or the path of a theme directory, not {type(value).__name__}"
        )
    return text_choice(value, origin)


def text_choice(value: str, origin: str) -> ThemeChoice:
    """A built-in name, an installed name or a path."""
    if value in THEMES:
        return THEMES[value]
    if THEME_NAME.fullmatch(value):
        if value not in installed_names():
            raise unknown(value)
        return ThemeRequest(value, origin, installed=True)
    return ThemeRequest(value, origin)


def shown(choice: ThemeChoice) -> str:
    return choice.name if isinstance(choice, Theme) else choice.value


def located(value: str, entry_name: str) -> Path:
    """The directory of the top-level package ``value``, found, not imported."""
    if not value.isidentifier():
        raise ValueError(
            f"the installed theme {entry_name!r} must name a top-level package "
            f"directory, not {value!r}"
        )
    spec = find_spec(value)
    if spec is None:
        raise ValueError(
            f"the package {value!r} of the installed theme {entry_name!r} "
            "cannot be found"
        )
    places = list(spec.submodule_search_locations or [])
    if len(places) != 1 or not Path(places[0]).is_dir():
        raise ValueError(
            f"the installed theme {entry_name!r} must be one package directory; "
            "a zipped or namespace package cannot hold a theme"
        )
    return Path(places[0])


def installed_themes() -> dict[str, Path]:
    """Every installed theme's directory by name, every entry checked."""
    found: dict[str, Path] = {}
    owners: dict[str, str] = {}
    for entry in entry_points(group=GROUP):
        name, owner = entry.name, getattr(entry.dist, "name", "?")
        if not THEME_NAME.fullmatch(name) or name in THEMES:
            raise ValueError(
                f"{owner}: the theme name {name!r} is invalid or built-in; "
                "a name is 1 to 40 of a-z, 0-9 and '-'"
            )
        root = located(entry.value, name)
        if name in found:
            raise ValueError(
                f"the theme {name!r} is installed by two distributions "
                f"({owners[name]}, {owner})"
            )
        found[name], owners[name] = root, owner
    return found


def installed_root(name: str) -> Path:
    themes = installed_themes()
    if name not in themes:
        raise unknown(name)
    return themes[name]


def named(name: str, theme: Theme) -> Theme:
    """``theme``, read for the installed name ``name``: the two must match."""
    if theme.name != name:
        raise ValueError(
            f"the installed theme {name!r} names itself {theme.name!r} "
            "in its theme.toml"
        )
    return theme


def load(choice: ThemeChoice, base: Path | None = None) -> Theme:
    """Read the theme ``choice`` requests; ``base`` is the directory of
    ``hinoki.toml``, else a relative path is read from the current directory."""
    if isinstance(choice, Theme):
        return choice
    if choice.installed:
        try:
            root = installed_root(choice.value)
            return named(choice.value, load_directory(root))
        except ValueError as error:
            raise ValueError(f"{choice.origin}: {error}") from error
    path, against = Path(choice.value).expanduser(), ""
    if not path.is_absolute():
        where = base or Path.cwd()
        kind = "the directory of hinoki.toml" if base else "the current directory"
        path, against = where / path, f" (resolved against {where}, {kind})"
    try:
        return load_directory(path)
    except ValueError as error:
        raise ValueError(f"{choice.origin}: {error}{against}") from error


async def asset_answer(theme: Theme, request: Request, path: str) -> Response:
    """The file ``<theme>/<file>`` names among the assets of ``theme``'s
    chain, or ``404``: only what each theme's manifest holds is served, with
    the bytes read when the theme loaded (so any server, WSGI too, sends it)."""
    name, _, file = path.partition("/")
    for each in theme.chain:
        if each.name == name and each.manifest is not None and file in each.files:
            return await stored_answer(each.manifest, each.files[file], request, file)
    raise HTTPError(HTTPStatus.NOT_FOUND, "not_found")


async def stored_answer(
    manifest: core.StaticManifest, data: bytes, request: Request, file: str
) -> Response:
    """The manifest's validators and caching for ``file`` with its loaded bytes."""
    status, headers, real = await manifest_lookup(
        manifest, request, file, private=False
    )
    if status == HTTPStatus.NOT_MODIFIED:
        return Response(status, b"", headers)
    if real is None:
        raise HTTPError(HTTPStatus.NOT_FOUND, "not_found")
    kind, rest = content_type(headers)
    return Response(HTTPStatus.OK, data, rest, kind)


__all__ = ["ThemeChoice", "ThemeRequest", "asset_answer", "choose", "load"]
