"""Load a directory theme's manifest, styles and asset inventory."""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import re
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import urlsplit

from hinoki import core
from hinoki.ui.themes import LAYOUTS, LIST_STYLES, THEMES, Theme, ThemeDirectory

THEME_NAME = re.compile(r"[a-z0-9-]{1,40}\Z")
TOKEN_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}\Z")
THEME_KEYS = frozenset(
    {
        "name",
        "label",
        "contract",
        "extends",
        "default_mode",
        "edit",
        "layout",
        "list_style",
        "css",
    }
)
CSS_FILE_BYTES = 512 * 1024
CSS_TOTAL_BYTES = 2 * 1024 * 1024
MANIFEST_BYTES = 64 * 1024
MAX_CHAIN = 4  # directory themes in one extends chain
# Assets are read into memory when the theme loads and served from there.
ASSET_FILE_BYTES = 2 * 1024 * 1024
ASSET_TOTAL_BYTES = 8 * 1024 * 1024
CSS_TOKEN = re.compile(
    r"""/\*.*?\*/|"[^"\r\n]*"|'[^'\r\n]*'|[@-]?[a-zA-Z_][\w-]*|[^ \t\r\n\f]""",
    re.DOTALL,
)
URL_FUNCTIONS = frozenset({"url", "src", "image", "image-set", "-webkit-image-set"})
TOML_HEADER = re.compile(r"\s*\[\[?\s*([^\]]*?)\s*\]")


class ThemeFileError(ValueError):
    """A problem of one file of a theme, at ``line`` and ``column`` (1-based)
    when it has a position: the message reads ``path:line:column: message``."""

    def __init__(
        self,
        path: Path,
        message: str,
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        where = f"{path}:{line}:{column}" if line and column else str(path)
        super().__init__(f"{where}: {message}")
        self.path = path
        self.message = message
        self.line = line
        self.column = column


class ManifestError(ValueError):
    """A problem of ``key`` in the ``table`` of ``theme.toml`` (``""`` for the
    top level), placed on its line when the theme is loaded."""

    def __init__(self, message: str, table: str, key: str) -> None:
        super().__init__(message)
        self.table = table
        self.key = key


class CSSError(ValueError):
    """A problem of a stylesheet at the character ``offset`` of its source."""

    def __init__(self, message: str, offset: int) -> None:
        super().__init__(message)
        self.offset = offset


def position(source: str, offset: int) -> tuple[int, int]:
    """The 1-based line and column of ``offset`` in ``source``."""
    before = source[:offset]
    return before.count("\n") + 1, offset - (before.rfind("\n") + 1) + 1


def key_position(source: str, table: str, key: str) -> tuple[int | None, int | None]:
    """Where ``key`` of ``table`` is written in a TOML ``source``: its
    ``key =`` line, or for a top-level key its table header."""
    assignment = re.compile(rf"""\s*(["']?){re.escape(key)}\1\s*=""")
    current = ""
    for number, text in enumerate(source.splitlines(), 1):
        column = len(text) - len(text.lstrip()) + 1
        header = TOML_HEADER.match(text)
        if header is not None:
            current = header.group(1).replace(" ", "")
            if not table and (current == key or current.startswith(f"{key}.")):
                return number, column
        elif current == table and assignment.match(text):
            return number, column
    return None, None


@contextlib.contextmanager
def placed(path: Path) -> Iterator[None]:
    """Turn a ``ManifestError`` into a ``ThemeFileError`` on its line."""
    try:
        yield
    except ManifestError as error:
        source = path.read_text(encoding="utf-8")
        line, column = key_position(source, error.table, error.key)
        raise ThemeFileError(path, str(error), line, column) from None


def read_bytes(path: Path, limit: int) -> bytes:
    if path.is_symlink():
        raise ValueError(f"{path}: a symbolic link is refused in a theme")
    if not path.is_file():
        raise ValueError(f"{path}: a regular file is required")
    try:
        with path.open("rb") as file:
            data = file.read(limit + 1)
    except OSError as error:
        raise ValueError(f"{path}: {error}") from None
    if len(data) > limit:
        raise ValueError(f"{path}: exceeds {limit} bytes")
    return data


def read_text(path: Path, limit: int) -> str:
    try:
        return read_bytes(path, limit).decode("utf-8")
    except UnicodeError as error:
        raise ValueError(f"{path}: {error}") from None


def table(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a table")
    return value


def known_keys(values: dict[str, object], keys: frozenset[str], where: str) -> None:
    """Refuse a key of the table ``where`` (``""`` for the top level) that
    is not one of ``keys``."""
    for key in sorted(values.keys() - keys):
        match = difflib.get_close_matches(key, sorted(keys), n=1)
        hint = f"; did you mean {match[0]}?" if match else ""
        raise ManifestError(f"unknown key {key}{hint}", where, key)


def text_option(values: dict[str, object], key: str, default: str = "") -> str:
    value = values.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"[theme] {key} must be a non-empty string", "theme", key)
    return value


def choice(values: dict[str, object], key: str, default: str, allowed: set[str]) -> str:
    value = text_option(values, key, default)
    if value not in allowed:
        raise ManifestError(
            f"[theme] {key} must be one of {', '.join(sorted(allowed))}", "theme", key
        )
    return value


def toml_error(path: Path, error: tomllib.TOMLDecodeError) -> ThemeFileError:
    line = getattr(error, "lineno", None)
    column = getattr(error, "colno", None)
    message = getattr(error, "msg", None) if line else None
    return ThemeFileError(path, message or str(error), line, column)


def manifest(path: Path) -> tuple[dict[str, object], dict[str, object]]:
    try:
        data = tomllib.loads(read_text(path, MANIFEST_BYTES))
    except tomllib.TOMLDecodeError as error:
        raise toml_error(path, error) from None
    known_keys(data, frozenset({"theme", "tokens"}), "")
    options = table(data.get("theme"), "[theme]")
    known_keys(options, THEME_KEYS, "theme")
    contract = options.get("contract")
    if type(contract) is not int or contract != 1:
        raise ManifestError("contract = 1 is required", "theme", "contract")
    return options, table(data.get("tokens", {}), "[tokens]")


def local_path(root: Path, name: str) -> Path:
    path = root
    for part in name.split("/"):
        path /= part
        if path.is_symlink():
            raise ValueError(f"{path}: a symbolic link is refused in a theme")
    return path


def asset_names(root: Path) -> tuple[str, ...]:
    assets = local_path(root, "assets")
    if not assets.exists():
        return ()
    if not assets.is_dir():
        raise ValueError(f"{assets}: expected a directory")
    found = []
    for path in sorted(assets.rglob("*")):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError(f"{path}: a symbolic link is refused in a theme")
        if path.is_dir():
            core.theme_file_name(f"{name}/asset.svg", stylesheet=False)
            continue
        core.theme_file_name(name, stylesheet=False)
        if not path.is_file():
            raise ValueError(f"{path}: a regular file is required")
        found.append(name)
    return tuple(found)


def check_url(text: str, assets: Mapping[str, str]) -> str | None:
    """Refuse a URL that leaves the page's origin or names a local file other
    than a theme asset; return the served address of an asset reference."""
    value = text.strip().strip("'\"")
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or value.startswith("//"):
        raise ValueError("cross-origin URLs are refused")
    if not value or value.startswith(("#", "/")):
        return None
    served = assets.get(parsed.path)
    if served is None:
        if parsed.path.startswith("assets/"):
            raise ValueError(f"asset {parsed.path!r} does not exist")
        raise ValueError(
            f"the relative URL {value!r} names no file of the theme's assets/ "
            "directory; write assets/<file>, or a path from the site root"
        )
    fragment = f"#{parsed.fragment}" if parsed.fragment else ""
    return f'"{served}{fragment}"'


def css_matches(source: str) -> list[re.Match[str]]:
    return [
        match
        for match in CSS_TOKEN.finditer(source)
        if not match.group().startswith("/*")
    ]


def css_tokens(source: str) -> list[str]:
    return [match.group() for match in css_matches(source)]


Edit = tuple[int, int, str]


def url_edit(
    matches: list[re.Match[str]], first: int, last: int, assets: Mapping[str, str]
) -> list[Edit]:
    """Check the URL of ``matches[first:last]``; an asset reference becomes
    its served address."""
    text = "".join(match.group() for match in matches[first:last])
    try:
        served = check_url(text, assets)
    except ValueError as error:
        raise CSSError(str(error), matches[first].start()) from None
    if served is None:
        return []
    return [(matches[first].start(), matches[last - 1].end(), served)]


def close_css_function(
    matches: list[re.Match[str]],
    frame: tuple[str, int],
    end: int,
    assets: Mapping[str, str],
) -> list[Edit]:
    name, opening = frame
    inner = matches[opening + 1 : end]
    if name not in {"url", "src"}:
        return []
    if len(inner) == 1 and inner[0].group().startswith(("'", '"')):
        return []  # a quoted URL, checked as a string of a URL function
    return url_edit(matches, opening + 1, end, assets) if inner else []


def css_edits(matches: list[re.Match[str]], assets: Mapping[str, str]) -> list[Edit]:
    """The asset references of a tokenized stylesheet, refusing ``@import``
    and an unclosed URL function."""
    tokens = [match.group() for match in matches]
    frames: list[tuple[str, int]] = []
    edits: list[Edit] = []
    for index, item in enumerate(tokens):
        if item.lower() == "@import":
            raise CSSError("@import is refused", matches[index].start())
        if item == "(":
            frames.append((tokens[index - 1].lower() if index else "", index))
        elif item == ")" and frames:
            edits += close_css_function(matches, frames.pop(), index, assets)
        elif frames and frames[-1][0] in URL_FUNCTIONS and item.startswith(("'", '"')):
            edits += url_edit(matches, index, index + 1, assets)
    for name, opening in frames:
        if name in URL_FUNCTIONS:
            raise CSSError("unclosed URL function", matches[opening].start())
    return edits


def check_css(source: str, assets: Mapping[str, str]) -> str:
    """``source`` once checked, with each asset reference served by address."""
    matches = css_matches(source)
    refused = [m.start() for m in matches if m.group() in {"'", '"', "\x00"}]
    if "\\" in source:
        refused.append(source.index("\\"))
    if refused:
        raise CSSError(
            "CSS escapes, NUL and unclosed strings are refused", min(refused)
        )
    for begin, finish, text in sorted(css_edits(matches, assets), reverse=True):
        source = source[:begin] + text + source[finish:]
    return source


def styles(root: Path, given: object, assets: Mapping[str, str]) -> str:
    if not isinstance(given, list):
        raise ManifestError(
            "[theme] css must be an array of file names", "theme", "css"
        )
    total = 0
    sources = []
    for name in given:
        if not isinstance(name, str):
            raise ManifestError(
                "[theme] css entries must be file names", "theme", "css"
            )
        core.theme_file_name(name, stylesheet=True)
        path = local_path(root, name)
        source = read_text(path, CSS_FILE_BYTES)
        total += len(source.encode("utf-8"))
        if total > CSS_TOTAL_BYTES:
            raise ValueError(
                f"{path}: theme CSS exceeds {CSS_TOTAL_BYTES} bytes in total"
            )
        try:
            sources.append(check_css(source, assets))
        except CSSError as error:
            line, column = position(source, error.offset)
            raise ThemeFileError(path, str(error), line, column) from None
    return "\n".join(sources)


def check_token(value: str, assets: Mapping[str, str]) -> str:
    if (
        any(character in value for character in ";{}<\\")
        or any(marker in value.lower() for marker in ("/*", "*/", "!important"))
        or re.search(r"[\x00-\x1f\x7f]", value) is not None
    ):
        raise ValueError("unsafe CSS token value")
    tokens = css_tokens(value)
    depth = 0
    for item in tokens:
        depth += (item == "(") - (item == ")")
        if depth < 0:
            raise ValueError("unbalanced CSS token value")
    if depth:
        raise ValueError("unbalanced CSS token value")
    return check_css(value, assets)


def tokens(
    values: dict[str, object], where: str, assets: Mapping[str, str]
) -> dict[str, str]:
    found: dict[str, str] = {}
    for key, value in values.items():
        if TOKEN_NAME.fullmatch(key) is None or not isinstance(value, str):
            raise ManifestError(
                f"{where}.{key}: expected a valid token name and string value",
                where,
                key,
            )
        try:
            found[key] = check_token(value, assets)
        except ValueError as error:
            raise ManifestError(f"{where}.{key}: {error}", where, key) from None
    return found


def load_directory(root: Path, trail: Trail = ()) -> Theme:
    """Read the theme at ``root`` and the directory themes it extends;
    ``trail`` holds the children already read, for cycles and depth."""
    root = root.expanduser().absolute()
    if root.is_symlink():
        raise ValueError(f"{root}: a symbolic link is refused in a theme")
    path = root / "theme.toml"
    with placed(path):
        options, values = manifest(path)
        name = text_option(options, "name")
        if not THEME_NAME.fullmatch(name) or name in THEMES:
            raise ManifestError(
                f"invalid or reserved theme name {name!r}", "theme", "name"
            )
        parent = text_option(options, "extends", "studio")
    here = (*trail, (root.resolve(), name))
    check_trail(root, here)
    base = parent_theme(root, parent, here)
    with placed(path):
        return assemble(root, name, options, values, base)


Trail = tuple[tuple[Path, str], ...]


def check_trail(root: Path, trail: Trail) -> None:
    """Refuse a cycle of ``extends``, one name twice and a chain too long."""
    *children, (real, name) = trail
    names = " -> ".join(each for _, each in trail)
    if any(path == real for path, _ in children):
        raise ValueError(f"{root}: a cycle of parent themes: {names}")
    if any(each == name for _, each in children):
        raise ValueError(f"{root}: the chain {names} holds the theme {name!r} twice")
    if len(trail) > MAX_CHAIN:
        raise ValueError(
            f"{root}: a theme chain holds at most {MAX_CHAIN} directory themes "
            f"({names})"
        )


def parent_theme(root: Path, parent: str, trail: Trail) -> Theme | None:
    """The theme ``extends`` names: built in, none, installed or a directory
    relative to ``root``."""
    if parent == "none":
        return None
    if parent in THEMES:
        return THEMES[parent]
    if THEME_NAME.fullmatch(parent):
        # theme_sources loads installed themes with this module: imported here
        from hinoki.ui import theme_sources  # noqa: PLC0415

        if parent not in theme_sources.installed_names():
            raise ValueError(f"{root}: unknown parent theme {parent!r}")
        found = theme_sources.installed_root(parent)
        return theme_sources.named(parent, load_directory(found, trail))
    path = Path(parent).expanduser()
    return load_directory(path if path.is_absolute() else root / path, trail)


def asset_manifest(root: Path, names: tuple[str, ...]) -> core.StaticManifest | None:
    """The static manifest serving ``assets/``; it must hold exactly the
    files the inventory checked."""
    if not names:
        return None
    folder = root / "assets"
    try:
        found = core.StaticManifest(folder)
    except core.StaticDirectoryError as error:
        raise ValueError(f"{folder}: {error}") from None
    files = [name.removeprefix("assets/") for name in names]
    if (
        found.root != str(folder.resolve())
        or len(found) != len(files)
        or not all(name in found for name in files)
    ):
        raise ValueError(f"{folder}: the files changed while the theme was loading")
    return found


def asset_files(root: Path, names: tuple[str, ...]) -> dict[str, bytes]:
    """The bytes of each checked asset, keyed by its path under ``assets/``."""
    files: dict[str, bytes] = {}
    total = 0
    for each in names:
        data = read_bytes(root / each, ASSET_FILE_BYTES)
        total += len(data)
        if total > ASSET_TOTAL_BYTES:
            raise ValueError(
                f"{root / 'assets'}: theme assets exceed {ASSET_TOTAL_BYTES} "
                "bytes in total"
            )
        files[each.removeprefix("assets/")] = data
    return files


def served_assets(
    name: str, manifest: core.StaticManifest | None, names: tuple[str, ...]
) -> dict[str, str]:
    """``assets/<file>`` -> the address a stylesheet beside the served assets
    uses: ``assets/<theme>/<file>?v=<token>``."""
    if manifest is None:
        return {}
    served = {}
    for each in names:
        file = each.removeprefix("assets/")
        served[each] = f"assets/{name}/{file}?v={manifest.token(file)}"
    return served


def assemble(
    root: Path,
    name: str,
    options: dict[str, object],
    values: dict[str, object],
    base: Theme | None,
) -> Theme:
    if (base is None or not base.base_styles) and (
        {"layout", "list_style"} & options.keys()
    ):
        raise ManifestError(
            "layout and list_style select base.css structures; "
            'a theme with extends = "none" draws its own',
            "theme",
            "layout" if "layout" in options else "list_style",
        )
    names = asset_names(root)
    manifest = asset_manifest(root, names)
    files = asset_files(root, names)
    assets = served_assets(name, manifest, names)
    style = styles(root, options.get("css", []), assets)
    parent = base or Theme(name, name, "page", {}, {}, {}, base_styles=False)
    light = table(values.get("light", {}), "[tokens.light]")
    dark = table(values.get("dark", {}), "[tokens.dark]")
    fixed = {k: v for k, v in values.items() if k not in {"dark", "light"}}
    return dataclasses.replace(
        parent,
        name=name,
        label=text_option(options, "label"),
        edit=choice(options, "edit", parent.edit, {"drawer", "page"}),
        default_mode=choice(
            options, "default_mode", parent.default_mode, {"light", "dark"}
        ),
        layout=choice(options, "layout", parent.layout, LAYOUTS),
        list_style=choice(options, "list_style", parent.list_style, LIST_STYLES),
        fixed={**parent.fixed, **tokens(fixed, "tokens", assets)},
        light={**parent.light, **tokens(light, "tokens.light", assets)},
        dark={**parent.dark, **tokens(dark, "tokens.dark", assets)},
        extra_css=f"{parent.extra_css}\n{style}" if base is not None else style,
        root=root,
        asset_names=names,
        chain=(ThemeDirectory(name, root, names, manifest, files), *parent.chain),
    )
