"""``hinoki theme new NAME --from THEME | --blank``: write a theme directory.

``--from`` copies a built-in or installed theme as a starting point: a
manifest extending it with its tokens, every built-in component (the
theme's own version when it has one) and an empty stylesheet. ``--blank``
writes the smallest theme that extends nothing. Either passes
``hinoki check --theme`` as written. Nothing is written over an existing
path, and an installed theme is located, never imported.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from pathlib import Path

from hinoki.ui.contexts import SHAPES, Shape
from hinoki.ui.templates import ASSETS, component_source
from hinoki.ui.theme_directory import THEME_NAME
from hinoki.ui.theme_sources import ThemeRequest, installed_names, load, unknown
from hinoki.ui.themes import THEMES, Theme

STARTER_CSS = """/* The theme's own rules, read after the theme it extends.
   Set tokens in theme.toml; style the hn-* classes here. */
"""
BLANK_CSS = """/* A theme that extends nothing: Hinoki's base styles are not loaded, so
   this stylesheet draws every page. */
body {
  margin: 0;
  font-family: system-ui, sans-serif;
  line-height: 1.5;
}

.hn-visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

.hn-skip {
  position: absolute;
  left: -9999px;
}

.hn-skip:focus {
  left: 1rem;
  top: 1rem;
}

:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 2px;
}
"""


class ThemeNewError(ValueError):
    """The theme cannot be written; nothing was."""


def label_of(name: str) -> str:
    return " ".join(part.capitalize() for part in name.split("-") if part)


def toml_text(value: str) -> str:
    """``value`` as a TOML basic string (JSON escapes are valid TOML)."""
    return json.dumps(value, ensure_ascii=False)


def theme_table(name: str, extends: str) -> list[str]:
    return [
        "[theme]",
        f"name = {toml_text(name)}",
        f"label = {toml_text(label_of(name))}",
        "contract = 1",
        f"extends = {toml_text(extends)}",
        'css = ["theme.css"]',
    ]


def token_lines(table: str, tokens: Mapping[str, str]) -> list[str]:
    if not tokens:
        return []
    values = [f"{key} = {toml_text(value)}" for key, value in tokens.items()]
    return ["", f"[{table}]", *values]


def manifest_text(name: str, source: Theme | None) -> str:
    """The ``theme.toml`` of a copy of ``source``, or of a blank theme."""
    if source is None:
        return "\n".join(theme_table(name, "none")) + "\n"
    lines = [
        *theme_table(name, source.name),
        *token_lines("tokens", source.fixed),
        *token_lines("tokens.light", source.light),
        *token_lines("tokens.dark", source.dark),
    ]
    return "\n".join(lines) + "\n"


def contract_comment(shape: Shape) -> str:
    return f"{{# {shape.name}, contract 1: {', '.join(shape.names)} #}}"


def component_text(source: Theme, shape: Shape) -> str:
    """``shape``'s component as ``source`` draws it: the nearest theme of
    its chain that has the file, else the built-in, under its contract."""
    for each in source.chain:
        path = each.root / "components" / f"{shape.name}.html"
        if path.is_file():
            return contract_comment(shape) + path.read_text(encoding="utf-8")
    return contract_comment(shape) + component_source(ASSETS / "components", shape)


def source_theme(value: str) -> Theme:
    """A built-in theme, or an installed one read from its directory."""
    if value in THEMES:
        return THEMES[value]
    if THEME_NAME.fullmatch(value) and value in installed_names():
        return load(ThemeRequest(value, "--from", installed=True))
    raise ThemeNewError(str(unknown(value)))


def checked_name(name: str) -> str:
    if THEME_NAME.fullmatch(name) is None:
        raise ThemeNewError(f"{name!r}: a theme name is 1 to 40 of a-z, 0-9 and '-'")
    if name in THEMES:
        raise ThemeNewError(f"{name} is a built-in theme; choose another name")
    return name


def write_theme(root: Path, name: str, source: Theme | None) -> None:
    """Write the theme directory; ``root`` must not exist yet."""
    root.mkdir(parents=True)
    (root / "assets").mkdir()
    (root / "theme.toml").write_text(manifest_text(name, source), encoding="utf-8")
    css = BLANK_CSS if source is None else STARTER_CSS
    (root / "theme.css").write_text(css, encoding="utf-8")
    if source is None:
        return
    components = root / "components"
    components.mkdir()
    for shape in SHAPES.values():
        text = component_text(source, shape)
        (components / f"{shape.name}.html").write_text(text, encoding="utf-8")


def run_new(args: argparse.Namespace) -> int:
    try:
        name = checked_name(args.name)
        root = Path(args.path or name).expanduser()
        if root.exists() or root.is_symlink():
            raise ThemeNewError(f"{root} already exists; choose another --path")
        source = None if args.blank else source_theme(args.source)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    write_theme(root, name, source)
    origin = "blank" if source is None else f"from {source.name}"
    print(f"created theme {name} ({origin}) in {root}")
    print(f"next: hinoki check --theme {root}")
    return 0


def run(args: argparse.Namespace) -> int:
    return run_new(args)


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    group = commands.add_parser("theme", help="create a theme directory")
    actions = group.add_subparsers(dest="action", required=True)
    new = actions.add_parser(
        "new",
        help="write a theme directory hinoki check --theme accepts",
        description="Write a theme directory: a copy of a built-in or installed "
        "theme (--from), or the smallest theme that extends nothing (--blank).",
    )
    new.add_argument("name", help="the theme's name: 1 to 40 of a-z, 0-9 and '-'")
    start = new.add_mutually_exclusive_group(required=True)
    start.add_argument(
        "--from",
        dest="source",
        metavar="THEME",
        help="copy this built-in or installed theme's tokens and components",
    )
    start.add_argument(
        "--blank", action="store_true", help="a theme that extends nothing"
    )
    new.add_argument(
        "--path", help="the directory to write (default: ./NAME); must not exist"
    )


__all__ = ["add_arguments", "run"]
