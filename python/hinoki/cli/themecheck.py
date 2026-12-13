"""Theme and template problems as ``hinoki check`` prints them: each with its
file, line and column and the source line it points at.

``hinoki check --theme PATH`` reads one theme directory, its chain and its
components without a project; ``hinoki check`` reports the configured theme
and the template directories of the application in the same form.
"""

from __future__ import annotations

import dataclasses
import difflib
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

from hinoki.ui.templates import ASSETS, TemplateError, Templates
from hinoki.ui.theme_directory import ThemeFileError, key_position, load_directory
from hinoki.ui.themes import THEMES, Theme

TOKEN_READ = re.compile(r"var\(\s*--hn-([a-z][a-z0-9-]*)")
TOKEN_TABLES = ("tokens", "tokens.light", "tokens.dark")


@dataclasses.dataclass(frozen=True, slots=True)
class Problem:
    """One problem of a theme or template file; ``line`` and ``column`` are
    1-based and ``None`` when the problem has no position."""

    level: str
    message: str
    file: Path | None = None
    line: int | None = None
    column: int | None = None


def causes(error: BaseException) -> Iterator[BaseException]:
    """``error`` and the exceptions it was raised from, outermost first."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def problems_of(error: BaseException) -> list[Problem]:
    """The placed problems ``error`` was raised from, else the error itself."""
    for each in causes(error):
        if isinstance(each, TemplateError) and each.problems:
            return [
                Problem("error", message, Path(file), line, column)
                for file, _, line, column, message in each.problems
            ]
        if isinstance(each, ThemeFileError):
            return [Problem("error", each.message, each.path, each.line, each.column)]
    return [Problem("error", str(error))]


def relative(path: Path, root: Path | None) -> str:
    """``path`` relative to ``root`` (the checked theme) or the current
    directory when it is inside it, else as given."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    for base in (root, Path.cwd()):
        if base is None:
            continue
        try:
            return absolute.relative_to(base).as_posix()
        except ValueError:
            continue
    return str(path)


def snippet(problem: Problem) -> list[str]:
    """The source line a placed problem points at, and a caret under it."""
    if problem.file is None or not problem.line or not problem.column:
        return []
    try:
        lines = problem.file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    if problem.line > len(lines):
        return []
    caret = " " * (problem.column - 1) + "^"
    return [f"{problem.line:>5} | {lines[problem.line - 1]}", f"{'':>5} | {caret}"]


def render(problem: Problem, prefix: str = "", root: Path | None = None) -> str:
    """``level: prefix file:line:column: message`` and its snippet."""
    where = ""
    if problem.file is not None:
        where = relative(problem.file, root)
        if problem.line and problem.column:
            where += f":{problem.line}:{problem.column}"
        where += ": "
    return "\n".join(
        [f"{problem.level}: {prefix}{where}{problem.message}", *snippet(problem)]
    )


def report(error: BaseException, prefix: str = "", root: Path | None = None) -> None:
    """Print every problem ``error`` holds to standard error."""
    for problem in problems_of(error):
        print(render(problem, prefix, root), file=sys.stderr)
    if any(getattr(each, "truncated", False) for each in causes(error)):
        print("note: more problems were found than are listed", file=sys.stderr)


def declared_name(root: Path) -> str:
    """The name ``theme.toml`` declares, else the directory's name."""
    try:
        data = tomllib.loads((root / "theme.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return root.name
    options = data.get("theme")
    name = options.get("name") if isinstance(options, dict) else None
    return name if isinstance(name, str) and name else root.name


def tokens_read(theme: Theme) -> set[str]:
    """The tokens Hinoki's built-in themes give, and every token the theme's
    stylesheets or the built-in components read."""
    known = {
        name
        for each in THEMES.values()
        for name in (*each.fixed, *each.light, *each.dark)
    }
    sources = [theme.extra_css]
    if theme.base_styles:
        sources += [(ASSETS / name).read_text(encoding="utf-8") for name in CSS_FILES]
    sources += [
        path.read_text(encoding="utf-8")
        for path in sorted((ASSETS / "components").glob("*.html"))
    ]
    return known.union(*(TOKEN_READ.findall(source) for source in sources))


CSS_FILES = ("base.css", "ui.css")


def token_warnings(theme: Theme, root: Path) -> list[Problem]:
    """A token the theme's manifest sets that nothing reads: a typo of a
    token name, most likely. A warning: a theme may set tokens ahead."""
    path = root / "theme.toml"
    source = path.read_text(encoding="utf-8")
    data = tomllib.loads(source).get("tokens", {})
    read = tokens_read(theme)
    found = []
    for where in TOKEN_TABLES:
        values = data
        for part in where.split(".")[1:]:
            values = values.get(part, {})
        for name in sorted(values):
            if (where == "tokens" and name in {"light", "dark"}) or name in read:
                continue
            close = difflib.get_close_matches(name, sorted(read), n=1)
            hint = f"; did you mean {close[0]!r}?" if close else ""
            message = f"{name!r} is not a token Hinoki or this theme's CSS reads{hint}"
            line, column = key_position(source, where, name)
            found.append(Problem("warning", message, path, line, column))
    return found


def check_theme(path: str) -> int:
    """``hinoki check --theme PATH``: 0 when the theme loads and composes,
    2 when it has a problem (each printed); a warning keeps 0."""
    root = Path(path).expanduser().absolute()
    prefix = f"theme {declared_name(root)}: "
    try:
        theme = load_directory(root)
        Templates(theme=theme, owner="hinoki check").prepare()
    except (TemplateError, ValueError) as error:
        report(error, prefix, root)
        return 2
    for warning in token_warnings(theme, root):
        print(render(warning, prefix, root), file=sys.stderr)
    print(f"theme {theme.name}: no problems")
    return 0


__all__ = ["check_theme", "report"]
