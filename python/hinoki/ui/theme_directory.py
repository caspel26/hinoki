"""Load a directory theme's manifest, styles and asset inventory."""

from __future__ import annotations

import dataclasses
import difflib
import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from hinoki import core
from hinoki.ui.themes import LAYOUTS, LIST_STYLES, THEMES, Theme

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
CSS_TOKEN = re.compile(
    r"""/\*.*?\*/|"[^"\r\n]*"|'[^'\r\n]*'|[@-]?[a-zA-Z_][\w-]*|[^ \t\r\n\f]""",
    re.DOTALL,
)
URL_FUNCTIONS = frozenset({"url", "src", "image", "image-set", "-webkit-image-set"})


def read_text(path: Path, limit: int) -> str:
    if path.is_symlink():
        raise ValueError(f"{path}: a symbolic link is refused in a theme")
    if not path.is_file():
        raise ValueError(f"{path}: a regular file is required")
    try:
        with path.open("rb") as file:
            data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"{path}: exceeds {limit} bytes")
        return data.decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError(f"{path}: {error}") from None


def table(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a table")
    return value


def known_keys(values: dict[str, object], keys: frozenset[str], where: str) -> None:
    for key in values.keys() - keys:
        match = difflib.get_close_matches(key, sorted(keys), n=1)
        hint = f"; did you mean {match[0]}?" if match else ""
        raise ValueError(f"{where}: unknown key {key}{hint}")


def text_option(values: dict[str, object], key: str, default: str = "") -> str:
    value = values.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"[theme] {key} must be a non-empty string")
    return value


def choice(values: dict[str, object], key: str, default: str, allowed: set[str]) -> str:
    value = text_option(values, key, default)
    if value not in allowed:
        raise ValueError(f"[theme] {key} must be one of {', '.join(sorted(allowed))}")
    return value


def manifest(path: Path) -> tuple[dict[str, object], dict[str, object]]:
    try:
        data = tomllib.loads(read_text(path, MANIFEST_BYTES))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: {error}") from None
    known_keys(data, frozenset({"theme", "tokens"}), str(path))
    options = table(data.get("theme"), "[theme]")
    known_keys(options, THEME_KEYS, str(path))
    contract = options.get("contract")
    if type(contract) is not int or contract != 1:
        raise ValueError(f"{path}: contract = 1 is required")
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


def check_url(text: str, assets: frozenset[str]) -> None:
    value = text.strip().strip("'\"")
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or value.startswith("//"):
        raise ValueError("cross-origin URLs are refused")
    if parsed.path.startswith("assets/") and parsed.path not in assets:
        raise ValueError(f"asset {parsed.path!r} does not exist")


def css_tokens(source: str) -> list[str]:
    return [
        match.group()
        for match in CSS_TOKEN.finditer(source)
        if not match.group().startswith("/*")
    ]


def close_css_function(
    tokens: list[str], frame: tuple[str, int], end: int, assets: frozenset[str]
) -> None:
    name, opening = frame
    if name in {"url", "src"}:
        check_url("".join(tokens[opening + 1 : end]), assets)


def check_css(source: str, assets: frozenset[str]) -> None:
    tokens = css_tokens(source)
    if "\\" in source or any(token in {"'", '"', "\x00"} for token in tokens):
        raise ValueError("CSS escapes, NUL and unclosed strings are refused")
    frames: list[tuple[str, int]] = []
    for index, item in enumerate(tokens):
        if item.lower() == "@import":
            raise ValueError("@import is refused")
        if item == "(":
            frames.append((tokens[index - 1].lower() if index else "", index))
        elif item == ")" and frames:
            close_css_function(tokens, frames.pop(), index, assets)
        elif frames and frames[-1][0] in URL_FUNCTIONS and item.startswith(("'", '"')):
            check_url(item, assets)
    if any(name in URL_FUNCTIONS for name, _ in frames):
        raise ValueError("unclosed URL function")


def styles(root: Path, given: object, assets: tuple[str, ...]) -> str:
    if not isinstance(given, list):
        raise ValueError("[theme] css must be an array of file names")
    total = 0
    sources = []
    inventory = frozenset(assets)
    for name in given:
        if not isinstance(name, str):
            raise ValueError("[theme] css entries must be file names")
        core.theme_file_name(name, stylesheet=True)
        path = local_path(root, name)
        source = read_text(path, CSS_FILE_BYTES)
        total += len(source.encode("utf-8"))
        if total > CSS_TOTAL_BYTES:
            raise ValueError(
                f"{path}: theme CSS exceeds {CSS_TOTAL_BYTES} bytes in total"
            )
        try:
            check_css(source, inventory)
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from None
        sources.append(source)
    return "\n".join(sources)


def check_token(value: str, assets: frozenset[str]) -> None:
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
    check_css(value, assets)


def tokens(
    values: dict[str, object], where: str, assets: tuple[str, ...]
) -> dict[str, str]:
    inventory = frozenset(assets)
    found: dict[str, str] = {}
    for key, value in values.items():
        if TOKEN_NAME.fullmatch(key) is None or not isinstance(value, str):
            raise ValueError(
                f"{where}.{key}: expected a valid token name and string value"
            )
        try:
            check_token(value, inventory)
        except ValueError as error:
            raise ValueError(f"{where}.{key}: {error}") from None
        found[key] = value
    return found


def load_directory(root: Path) -> Theme:
    """Read the theme at ``root``, with a built-in parent or no base styles."""
    root = root.expanduser().absolute()
    if root.is_symlink():
        raise ValueError(f"{root}: a symbolic link is refused in a theme")
    options, values = manifest(root / "theme.toml")
    name = text_option(options, "name")
    if not THEME_NAME.fullmatch(name) or name in THEMES:
        raise ValueError(f"{root}: invalid or reserved theme name {name!r}")
    parent_name = text_option(options, "extends", "studio")
    if parent_name != "none" and parent_name not in THEMES:
        raise ValueError(f"{root}: unknown parent theme {parent_name!r}")
    base = THEMES.get(parent_name)
    return assemble(root, name, options, values, base)


def assemble(
    root: Path,
    name: str,
    options: dict[str, object],
    values: dict[str, object],
    base: Theme | None,
) -> Theme:
    if base is None and ({"layout", "list_style"} & options.keys()):
        raise ValueError(
            "layout and list_style select base.css structures; "
            'a theme with extends = "none" draws its own'
        )
    assets = asset_names(root)
    style = styles(root, options.get("css", []), assets)
    parent = base or Theme(name, name, "page", {}, {}, {}, base_styles=False)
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
        fixed={
            **parent.fixed,
            **tokens(
                {k: v for k, v in values.items() if k not in {"dark", "light"}},
                "tokens",
                assets,
            ),
        },
        light={
            **parent.light,
            **tokens(
                table(values.get("light", {}), "[tokens.light]"), "tokens.light", assets
            ),
        },
        dark={
            **parent.dark,
            **tokens(
                table(values.get("dark", {}), "[tokens.dark]"), "tokens.dark", assets
            ),
        },
        extra_css=f"{parent.extra_css}\n{style}" if base is not None else style,
        root=root,
        asset_names=assets,
    )
