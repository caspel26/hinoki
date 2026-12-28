"""Typed, immutable settings with environment loading (no Pydantic).

    class BlogSettings(AppSettings):
        jwt_secret: Secret
        database: DatabaseSettings

    settings = BlogSettings.load(prefix="BLOG_", dotenv=".env")
    app = Hinoki(settings=settings)

See ``docs/settings.md``. Errors name keys and reasons, never values.
"""

from __future__ import annotations

import dataclasses
import difflib
import functools
import ipaddress
import logging
import logging.config
import math
import os
import re
import sys
import tomllib
import types
import typing
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, Literal, Self, dataclass_transform
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hinoki import core, jsontext
from hinoki.context import request_id
from hinoki.fields import Secret as Secret  # noqa: PLC0414 - re-exported
from hinoki.fields import secret_keys
from hinoki.keyring import KeyRing as DataKeyRing
from hinoki.mfakeys import KeyRing
from hinoki.renderers import JSONRenderer, is_default_json_renderer
from hinoki.runtime.config import MAX_REQUEST_INPUT_BYTES, RuntimeConfig
from hinoki.target import load_target

__all__ = [
    "AppSettings",
    "CacheSettings",
    "CompressionSettings",
    "CookieFormat",
    "CorsSettings",
    "DatabaseEngine",
    "DatabaseSettings",
    "DocsBrand",
    "DocsContact",
    "DocsLicense",
    "EmailBackend",
    "EmailSettings",
    "FrameOptions",
    "LoggingSettings",
    "MetricsSettings",
    "RedisSettings",
    "ReferrerPolicy",
    "ResponseSettings",
    "SecurityHeader",
    "SecuritySettings",
    "ServerSettings",
    "Settings",
    "SettingsError",
]

TRUE = frozenset({"1", "true", "yes", "on"})
FALSE = frozenset({"0", "false", "no", "off"})
LEVELS = ("debug", "info", "warning", "error", "critical")
SEPARATOR = "__"
MAX_BODY_LIMIT = 1 << 30  # 1 GiB: a larger "limit" is no limit
MAX_SYNC_WORKERS = 1024
MAX_PORT = 65536
MIN_CURSOR_SECRET = 32  # bytes; the Rust codec enforces the same floor
MAX_WORKERS = 256
# Tokio threads per Kiso worker when ``server.runtime_threads`` is unset.
KISO_RUNTIME_THREADS = 2
MAX_CONNECTIONS = 1_000_000
MAX_READ_TIMEOUT = 3600
RUST_ONLY = (
    "max_connections",
    "header_read_timeout",
    "body_read_timeout",
    "write_timeout",
    "native_dispatch",
)
# What Granian cannot honour: the limits above and how Kiso formats its log.
KISO_ONLY = (
    *RUST_ONLY,
    "access_log_format",
    "access_log_skip",
    "access_log_slow_ms",
    "recent_requests",
    "server_timing",
    "sighup",
    "reuse_port",
)
QUOTED = 2  # shortest quoted value: the two quotes
MAX_CORS_AGE = 86400
METRICS_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
MAX_METRICS_BUCKETS = 32
MIN_SNAPSHOT_INTERVAL = 0.1
MAX_SNAPSHOT_INTERVAL = 60.0
COMPRESSION_ENCODINGS = ("br", "gzip")
COMPRESSION_TYPES = (
    "text/*",
    "application/json",
    "*/*+json",
    "application/xml",
    "*/*+xml",
    "application/javascript",
    "application/x-ndjson",
    "image/svg+xml",
)
MAX_COMPRESSION_MIN_SIZE = 16 << 20
MAX_COMPRESSION_SLOTS = 65536
MAX_GZIP_LEVEL = 9
MAX_BROTLI_QUALITY = 9
MEDIA_RULE = re.compile(
    r"(?:\*/\*\+[a-z0-9.+-]+|[a-z0-9!#$&^_.+-]+/(?:\*|[a-z0-9!#$&^_.+-]+))",
    re.ASCII | re.IGNORECASE,
)
HSTS_MAX_SECONDS = 63_072_000
HSTS_PRELOAD_MIN_SECONDS = 31_536_000
MIN_STATUS = 100
MAX_STATUS = 599
ANY = "*"
HOST_PATTERN = re.compile(
    r"\.?(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)(?:\.[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?)*",
    re.ASCII | re.IGNORECASE,
)
ORIGIN = re.compile(
    r"[a-z][a-z0-9+.-]*://(?:[a-z0-9.-]+|\[[0-9a-f:.]+\])(?::[0-9]{1,5})?",
    re.ASCII | re.IGNORECASE,
)
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9a-z-]+", re.ASCII | re.IGNORECASE)
REQUEST_ID_HEADER_CONFLICTS = frozenset(
    {
        "allow",
        "cache-control",
        "connection",
        "content-encoding",
        "content-length",
        "content-range",
        "content-security-policy",
        "content-type",
        "date",
        "host",
        "location",
        "referrer-policy",
        "retry-after",
        "server",
        "set-cookie",
        "strict-transport-security",
        "transfer-encoding",
        "vary",
        "www-authenticate",
        "x-content-type-options",
        "x-frame-options",
        "x-request-id",
    }
)


class SettingsError(ValueError):
    """The configuration is invalid; ``problems`` lists every one (no values)."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("invalid settings:\n" + "\n".join(f"  {p}" for p in problems))
        self.problems = problems


@dataclass_transform(frozen_default=True, kw_only_default=True)
@dataclasses.dataclass(frozen=True, kw_only=True)
class Settings:
    """Base class: subclasses are keyword-only frozen dataclasses."""

    __env_prefix__: ClassVar[str] = ""
    __dotenv__: ClassVar[str | None] = None
    __toml__: ClassVar[str | None] = None

    def __init_subclass__(
        cls,
        prefix: str | None = None,
        dotenv: str | None = None,
        toml: str | None = None,
        **options: Any,
    ) -> None:
        """``class BlogSettings(AppSettings, prefix="BLOG_", dotenv=".env")``
        declares where the class reads its variables, so ``BlogSettings.load()``,
        ``hinoki settings`` and ``serve`` need no repeated arguments.
        A subclass inherits what its parent declared."""
        super().__init_subclass__(**options)
        if prefix is not None:
            cls.__env_prefix__ = prefix
        if dotenv is not None:
            cls.__dotenv__ = dotenv
        if toml is not None:
            cls.__toml__ = toml
        dataclasses.dataclass(frozen=True, kw_only=True)(cls)

    @classmethod
    def fields_of(cls) -> dict[str, Any]:
        """Field name to resolved type."""
        return resolved_hints(typing.cast(Any, cls))

    @classmethod
    def load(
        cls,
        *,
        prefix: str | None = None,
        env: Mapping[str, str] | None = None,
        dotenv: str | os.PathLike[str] | None = None,
        toml: str | os.PathLike[str] | None = None,
        overrides: Mapping[str, Any] | None = None,
        strict: bool = True,
    ) -> Self:
        """Build the settings. Precedence: ``overrides``, ``env`` (default: the
        process environment), dotenv, TOML file, and field defaults.

        ``strict`` (default) makes a variable that starts with ``prefix`` and
        looks like a setting but names no field an error, which catches typos;
        other variables that only share the prefix are ignored. With an empty
        prefix nothing can be told apart from the rest of the environment, so
        no typo check happens.

        ``prefix``, ``dotenv`` and ``toml`` default to what the class declared."""
        prefix = cls.__env_prefix__ if prefix is None else prefix
        dotenv = cls.__dotenv__ if dotenv is None else dotenv
        toml = cls.__toml__ if toml is None else toml
        source, _, problems = gather(cls, prefix, env, dotenv, toml)
        found = build(cls, prefix, source, dict(overrides or {}), problems)
        if strict and prefix:
            problems += unknown_settings(source, prefix, known_keys(cls, prefix))
        if problems or found is None:
            raise SettingsError(problems or ["could not build the settings"])
        return typing.cast(Self, found)

    @classmethod
    def explain(
        cls,
        *,
        prefix: str | None = None,
        env: Mapping[str, str] | None = None,
        dotenv: str | os.PathLike[str] | None = None,
        toml: str | os.PathLike[str] | None = None,
        overrides: Mapping[str, Any] | None = None,
        strict: bool = True,
    ) -> list[SettingRow]:
        """Load like ``load`` and say, for every value, where it came from:
        ``override``, ``environment``, ``.env``, ``toml``, ``file`` (a ``*_FILE``
        variable) or ``default``. Secrets are redacted."""
        prefix = cls.__env_prefix__ if prefix is None else prefix
        dotenv = cls.__dotenv__ if dotenv is None else dotenv
        toml = cls.__toml__ if toml is None else toml
        found = cls.load(
            prefix=prefix,
            env=env,
            dotenv=dotenv,
            toml=toml,
            overrides=overrides,
            strict=strict,
        )
        _, origins, _ = gather(cls, prefix, env, dotenv, toml)
        return rows_of(found, prefix, origins, dict(overrides or {}))

    @classmethod
    def example(cls, prefix: str | None = None) -> str:
        """A ``.env.example``: every variable with its default, required ones and
        secrets left blank, and a comment with the type."""
        return example_of(cls, cls.__env_prefix__ if prefix is None else prefix)

    def describe(self) -> dict[str, Any]:
        """The effective values as plain data, secrets redacted."""
        return typing.cast(dict[str, Any], describe(self))

    def __post_init__(self) -> None:
        for name, hint in self.fields_of().items():
            value = getattr(self, name, None)
            if not is_secret_hint(hint):
                continue
            if isinstance(value, str):  # built in code
                object.__setattr__(self, name, Secret(value))
            elif isinstance(value, Sequence) and not isinstance(
                value, bytes | bytearray | memoryview
            ):
                object.__setattr__(
                    self,
                    name,
                    tuple(Secret(v) if isinstance(v, str) else v for v in value),
                )
        self.validate()

    def validate(self) -> None:
        """Override to check relations between fields; raise ``ValueError``.
        The message is shown in ``SettingsError``: never put a field's value in it."""


@functools.cache
def resolved_hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


@dataclasses.dataclass(frozen=True, slots=True)
class SettingRow:
    """One effective value: the variable name, the value as shown (secrets are
    ``***``), and where it came from."""

    key: str
    value: str
    origin: str


FILE_SUFFIX = "_FILE"
MAX_SECRET_FILE = 64 * 1024
MIN_SECRET = 32  # bytes: the shortest server secret accepted
MAX_SESSION_HOURS = 24 * 30
MAX_MFA_MINUTES = 60
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 128


def gather(
    cls: type[Settings],
    prefix: str,
    env: Mapping[str, str] | None,
    dotenv: str | os.PathLike[str] | None,
    toml: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], dict[str, str], list[str]]:
    """The merged variables, where each came from, and any problems reading
    ``*_FILE`` secrets. The environment beats the dotenv file."""
    source: dict[str, Any] = {}
    origins: dict[str, str] = {}
    problems: list[str] = []
    if toml is not None:
        toml_source = read_toml_source(cls, prefix, toml, problems)
        source.update(toml_source)
        origins.update(dict.fromkeys(toml_source, "toml"))
    if dotenv is not None and Path(dotenv).is_file():
        for key, value in parse_dotenv(
            Path(dotenv).read_text(encoding="utf-8")
        ).items():
            source[key], origins[key] = value, ".env"
    for key, value in (os.environ if env is None else env).items():
        source[key], origins[key] = value, "environment"
    known = known_keys(cls, prefix)
    for key in sorted(k for k in source if k.endswith(FILE_SUFFIX)):
        target = key.removesuffix(FILE_SUFFIX)
        if target not in known:
            continue  # left for the unknown-setting check
        path = source.pop(key)
        origins.pop(key, None)
        if target in source:
            problems.append(f"{target}: set both directly and through {key}")
            continue
        text = read_secret_file(key, path, problems)
        if text is not None:
            source[target], origins[target] = text, "file"
    return source, origins, problems


def read_toml_source(
    cls: type[Settings],
    prefix: str,
    path: str | os.PathLike[str],
    problems: list[str],
) -> dict[str, Any]:
    """Read and flatten a TOML file without exposing parser details or values."""
    toml_path = Path(path)
    try:
        document = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        problems.append(f"{toml_path}: TOML file cannot be read or parsed")
        return {}
    return flatten_toml(cls, prefix, document, problems)


def flatten_toml(
    cls: type[Settings],
    prefix: str,
    table: Mapping[str, Any],
    problems: list[str],
    path: str = "",
) -> dict[str, Any]:
    """Flatten TOML tables to the keys used by environment variables."""
    flattened: dict[str, Any] = {}
    hints = cls.fields_of()
    for name, value in table.items():
        key = f"{path}{name.upper()}"
        field_name = next(
            (field for field in hints if field.casefold() == name.casefold()), None
        )
        hint = hints.get(field_name) if field_name is not None else None
        flattened.update(_flatten_toml_value(prefix, key, hint, value, problems))
    return flattened


def _flatten_toml_value(  # noqa: PLR0911 - direct result per TOML value kind
    prefix: str, key: str, hint: Any, value: Any, problems: list[str]
) -> dict[str, Any]:
    full = prefix + key
    if is_secret_hint(hint):
        problems.append(f"{full}: secrets must come from environment or *_FILE")
        return {}
    if isinstance(hint, type) and issubclass(hint, Settings):
        if isinstance(value, Mapping):
            return flatten_toml(hint, prefix, value, problems, key + SEPARATOR)
        problems.append(f"{full}: a settings group must be a TOML table")
        return {}
    if isinstance(value, dict):
        if hint is not None:
            problems.append(f"{full}: TOML value has an incompatible type")
            return {}
        return {full: value}  # strict unknown-key checking reports its path
    if hint is not None and not toml_value_matches(hint, value):
        problems.append(f"{full}: TOML value has an incompatible type")
        return {}
    return {full: value}


def is_secret_hint(hint: Any) -> bool:
    if hint is Secret:
        return True
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType, list, tuple):
        return any(is_secret_hint(arg) for arg in typing.get_args(hint))
    return False


def toml_value_matches(hint: Any, value: Any) -> bool:
    """Check TOML's native type before applying the shared settings converter."""
    origin = typing.get_origin(hint)
    arguments = typing.get_args(hint)
    if origin in (typing.Union, types.UnionType):
        return _matches_union(arguments, value)
    if origin is Literal:
        return _matches_literal(arguments, value)
    if origin in (list, tuple):
        return _matches_sequence(arguments, value)
    return _matches_scalar(hint, value)


def _matches_union(arguments: tuple[Any, ...], value: Any) -> bool:
    return any(
        value is None if option is type(None) else toml_value_matches(option, value)
        for option in arguments
    )


def _matches_literal(arguments: tuple[Any, ...], value: Any) -> bool:
    return any(type(value) is type(choice) and value == choice for choice in arguments)


def _matches_sequence(arguments: tuple[Any, ...], value: Any) -> bool:
    return isinstance(value, list) and all(
        toml_value_matches(arguments[0], item) for item in value
    )


def _matches_scalar(hint: Any, value: Any) -> bool:  # noqa: PLR0911 - type checks
    if hint is bool:
        return isinstance(value, bool)
    if hint is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if hint is float:
        return isinstance(value, int | float) and not isinstance(value, bool)
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        return isinstance(value, str)
    if hint is str:
        return isinstance(value, str)
    return False


def read_secret_file(key: str, path: str, problems: list[str]) -> str | None:
    """The content of a secret file without its trailing newline. Only a regular
    file up to 64 KiB; the problem names the variable, never the content."""
    target = Path(path)
    try:
        if not target.is_file() or target.stat().st_size > MAX_SECRET_FILE:
            problems.append(f"{key}: must name a regular file of at most 64 KiB")
            return None
        return target.read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError):
        problems.append(f"{key}: the file cannot be read as text")
        return None


def rows_of(
    value: Settings,
    prefix: str,
    origins: Mapping[str, str],
    overrides: dict[str, Any],
    path: str = "",
) -> list[SettingRow]:
    rows: list[SettingRow] = []
    for item in dataclasses.fields(value):
        if item.name.startswith("_"):
            continue
        key = f"{path}{item.name.upper()}"
        current = getattr(value, item.name)
        if isinstance(current, Settings):
            nested = overrides.get(item.name)
            rows += rows_of(
                current,
                prefix,
                origins,
                dict(nested) if isinstance(nested, Mapping) else {},
                key + SEPARATOR,
            )
            continue
        origin = (
            "override"
            if item.name in overrides
            else origin_of(item, current, origins.get(prefix + key, "default"))
        )
        rows.append(SettingRow(prefix + key, str(describe(current)), origin))
    return rows


def origin_of(item: dataclasses.Field[Any], current: Any, origin: str) -> str:
    if origin == "default" and replaced_default(item, current):
        return "section default"
    return origin


def replaced_default(item: dataclasses.Field[Any], current: Any) -> bool:
    """Whether ``current`` differs from the default the field's own class declares,
    because the enclosing class declared another default for the group."""
    if item.default is not dataclasses.MISSING:
        own = item.default
    elif item.default_factory is not dataclasses.MISSING:
        own = item.default_factory()
    else:
        return False
    return bool(own != current)


TYPE_NAMES = {str: "text", int: "integer", float: "number", bool: "true/false"}


def is_secret_ring_union(options: list[Any]) -> bool:
    """Whether ``options`` is ``Secret`` paired with ``tuple[Secret, ...]``."""
    return set(options) == {Secret, tuple[Secret, ...]}


def type_name(hint: Any) -> str:  # noqa: PLR0911 - one answer per kind of hint
    if hint is Secret:
        return "secret"
    origin = typing.get_origin(hint)
    if origin is Literal:
        return "one of " + "|".join(typing.get_args(hint))
    if origin in (typing.Union, types.UnionType):
        args = typing.get_args(hint)
        inner = [a for a in args if a is not type(None)]
        suffix = ", optional" if type(None) in args else ""
        if is_secret_ring_union(inner):
            return f"secret or comma-separated secrets{suffix}"
        return f"{type_name(inner[0])}{suffix}"
    if origin in (list, tuple):
        return "comma-separated " + type_name(typing.get_args(hint)[0])
    return TYPE_NAMES.get(hint, getattr(hint, "__name__", str(hint)))


def example_of(cls: type[Settings], prefix: str, path: str = "") -> str:
    lines: list[str] = []
    for name, hint in cls.fields_of().items():
        if name.startswith("_") or typing.get_origin(hint) is typing.ClassVar:
            continue
        key = f"{path}{name.upper()}"
        if isinstance(hint, type) and issubclass(hint, Settings):
            lines.append(example_of(hint, prefix, key + SEPARATOR))
            continue
        lines.append(example_line(cls, name, hint, prefix + key))
    return "\n".join(lines)


def example_line(cls: type[Settings], name: str, hint: Any, variable: str) -> str:
    """One field of a ``.env.example``: a type comment, then the variable."""
    field = {f.name: f for f in dataclasses.fields(cls)}[name]
    required = has_default(cls, name) is False
    default = "" if required or is_secret_hint(hint) else describe_default(field)
    note = type_name(hint) + (", required" if required else "")
    # A blank line would set the empty value; leave an optional one commented
    # so a copied example keeps the default.
    comment = "# " if default == "" and not required else ""
    return f"# {note}\n{comment}{variable}={default}"


def describe_default(field: dataclasses.Field[Any]) -> str:  # noqa: PLR0911
    if field.default is not dataclasses.MISSING:
        value = field.default
    elif field.default_factory is not dataclasses.MISSING:
        value = field.default_factory()
        if isinstance(value, Settings):
            return ""
    else:
        return ""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        return ",".join(str(v) for v in value)
    return str(value)


def describe(value: Any) -> Any:
    if isinstance(value, Secret):
        return "***"
    if isinstance(value, Settings):
        return {
            f.name: describe(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
    if isinstance(value, list | tuple):
        return [describe(v) for v in value]
    return value


def parse_dotenv(text: str) -> dict[str, str]:
    """``KEY=value`` lines; ``#`` comments, blank lines, optional ``export``,
    matching single or double quotes removed. No expansion, no multi-line values."""
    return dict(core.parse_dotenv(text))


def known_keys(cls: type[Settings], prefix: str, path: str = "") -> set[str]:
    keys: set[str] = set()
    for name, hint in cls.fields_of().items():
        if name.startswith("_") or typing.get_origin(hint) is typing.ClassVar:
            continue
        key = f"{path}{name.upper()}"
        if isinstance(hint, type) and issubclass(hint, Settings):
            keys |= known_keys(hint, prefix, key + SEPARATOR)
        else:
            keys.add(prefix + key)
    return keys


TYPO_SIMILARITY = 0.8


def unknown_settings(
    source: Mapping[str, Any], prefix: str, known: set[str]
) -> list[str]:
    """Problems for variables with the prefix that look like a misspelt
    setting: their first word starts a known setting (``SERVER__PROT``,
    ``SERVER_PORT``) or they are close to one (``DEBUGG``). Others, such as
    systemd's ``JOURNAL_STREAM`` for the prefix ``JOURNAL_``, belong to another
    program and are ignored."""
    names = [key.removeprefix(prefix) for key in known]
    words = {_first_word(name) for name in names}
    return [
        f"{key}: unknown setting"
        for key in sorted(source)
        if key.startswith(prefix)
        and key not in known
        and (
            _first_word(rest := key.removeprefix(prefix)) in words
            or difflib.get_close_matches(rest, names, n=1, cutoff=TYPO_SIMILARITY)
        )
    ]


def _first_word(name: str) -> str:
    return name.split("_", 1)[0]


MISSING = object()


def build(
    cls: type[Settings],
    prefix: str,
    source: Mapping[str, Any],
    overrides: dict[str, Any],
    problems: list[str],
    path: str = "",
    base: Settings | None = None,
) -> Any:
    """An instance of ``cls`` or ``None`` (with every problem appended). A field
    nothing configures takes its value from ``base`` (the default the enclosing
    class declares for this group), else from the field's own default."""
    values: dict[str, Any] = {}
    failed = False
    for name, hint in cls.fields_of().items():
        if name.startswith("_") or typing.get_origin(hint) is typing.ClassVar:
            continue
        value = _build_field(
            cls, name, hint, prefix, source, overrides, problems, path, base
        )
        failed |= value is MISSING
        if value is DEFAULT and base is not None:
            value = getattr(base, name)
        if value is not MISSING and value is not DEFAULT:
            values[name] = value
    if failed:
        return None
    return _construct_settings(cls, prefix, path, values, problems)


def _build_field(  # noqa: PLR0913, PLR0917 - settings build context is shared through recursion
    cls: type[Settings],
    name: str,
    hint: Any,
    prefix: str,
    source: Mapping[str, Any],
    overrides: dict[str, Any],
    problems: list[str],
    path: str,
    base: Settings | None = None,
) -> Any:
    key = f"{path}{name.upper()}"
    if not (isinstance(hint, type) and issubclass(hint, Settings)):
        return scalar(cls, name, hint, prefix + key, source, overrides, problems)
    nested = overrides.get(name, {})
    if not isinstance(nested, Mapping):
        problems.append(f"{prefix}{key}: overrides for a group must be a mapping")
        nested = {}
    inner = (
        getattr(base, name) if base is not None else section_default(cls, name, hint)
    )
    value = build(hint, prefix, source, dict(nested), problems, key + SEPARATOR, inner)
    return MISSING if value is None else value


def section_default(cls: type[Settings], name: str, hint: type[Settings]) -> Any:
    """The group value ``cls`` declares as the default of field ``name``, if any."""
    field = next(f for f in dataclasses.fields(cls) if f.name == name)
    if field.default is not dataclasses.MISSING:
        value = field.default
    elif field.default_factory is not dataclasses.MISSING:
        value = field.default_factory()
    else:
        return None
    return value if isinstance(value, hint) else None


def _construct_settings(
    cls: type[Settings],
    prefix: str,
    path: str,
    values: dict[str, Any],
    problems: list[str],
) -> Any:
    try:
        return cls(**values)
    except (ValueError, TypeError) as reason:  # never carries a configured value
        problems.append(f"{prefix}{path.removesuffix(SEPARATOR)}: {reason}")
    return None


DEFAULT = object()


def scalar(
    cls: type[Settings],
    name: str,
    hint: Any,
    full: str,
    source: Mapping[str, Any],
    overrides: dict[str, Any],
    problems: list[str],
) -> Any:
    """The converted value (which may be ``None``), ``DEFAULT`` when the field
    default applies, or ``MISSING`` after recording a problem."""
    if name in overrides:
        raw = overrides[name]
    elif full in source:
        raw = source[full]
    elif has_default(cls, name):
        return DEFAULT
    else:
        problems.append(f"{full}: required, not set")
        return MISSING
    try:
        return convert(hint, raw)
    except ValueError as reason:
        problems.append(f"{full}: {reason}")
        return MISSING


def has_default(cls: type[Settings], name: str) -> bool:
    field = next(f for f in dataclasses.fields(cls) if f.name == name)
    return (
        field.default is not dataclasses.MISSING
        or field.default_factory is not dataclasses.MISSING
    )


def convert_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in TRUE | FALSE:
        return text in TRUE
    raise ValueError("must be true or false")


INTEGER = re.compile(r"[+-]?[0-9]{1,18}", re.ASCII)
DECIMAL = re.compile(
    r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]{1,4})?", re.ASCII
)


def convert_int(raw: Any) -> int:
    if isinstance(raw, bool):
        raise ValueError("must be an integer")
    if isinstance(raw, int):
        return raw
    text = str(raw).strip()
    if not INTEGER.fullmatch(text):  # no underscores, no other scripts' digits
        raise ValueError("must be an integer")
    return int(text)


def convert_float(raw: Any) -> float:
    if isinstance(raw, bool):
        raise ValueError("must be a number")
    text = str(raw).strip()
    if not isinstance(raw, int | float) and not DECIMAL.fullmatch(text):
        raise ValueError("must be a number")
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("must be a finite number")
    return number


SCALARS: dict[Any, Callable[[Any], Any]] = {
    bool: convert_bool,
    int: convert_int,
    float: convert_float,
    str: lambda raw: raw if isinstance(raw, str) else str(raw),
    Secret: lambda raw: raw if isinstance(raw, Secret) else Secret(str(raw)),
}


def convert_secret_ring(
    raw: Any, *, required: bool = False
) -> Secret | tuple[Secret, ...] | None:
    if raw is None or raw == "":
        if required:
            raise ValueError("cannot be empty")
        return None
    if isinstance(raw, list | tuple):
        if not raw:
            raise ValueError("cannot be empty")
        return tuple(convert(Secret, part) for part in raw)
    if isinstance(raw, str) and "," in raw:
        parts = [part.strip() for part in raw.split(",") if part.strip()]
        if not parts:
            raise ValueError("cannot be empty")
        return tuple(Secret(part) for part in parts)
    return raw if isinstance(raw, Secret) else Secret(str(raw))


def convert_optional(hint: Any, raw: Any) -> Any:
    arguments = typing.get_args(hint)
    options = [a for a in arguments if a is not type(None)]
    optional = len(arguments) == len(options) + 1
    if is_secret_ring_union(options):
        return convert_secret_ring(raw, required=not optional)
    if len(options) != 1 or not optional:
        raise ValueError("unsupported union type")
    if raw is None or raw == "":
        return None
    return convert(options[0], raw)


def convert_list(hint: Any, raw: Any) -> list[Any] | tuple[Any, ...]:
    """``list[T]`` or the immutable ``tuple[T, ...]`` (preferred in settings)."""
    item = typing.get_args(hint)[0]
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",") if part.strip()]
    if not isinstance(raw, list | tuple):
        raise ValueError("must be a list")
    converted = [convert(item, part) for part in raw]
    return tuple(converted) if typing.get_origin(hint) is tuple else converted


def convert(hint: Any, raw: Any) -> Any:  # noqa: PLR0911 - each setting type has a direct conversion
    """``raw`` (environment text or an ``overrides`` value) as ``hint``."""
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType):
        return convert_optional(hint, raw)
    if origin is Literal:
        choices = typing.get_args(hint)
        if raw not in choices:
            raise ValueError(f"must be one of {list(choices)}")
        return raw
    if origin in (list, tuple):
        return convert_list(hint, raw)
    if hint in SCALARS:
        return SCALARS[hint](raw)
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        if isinstance(raw, hint):
            return raw
        try:
            return hint(raw)
        except (TypeError, ValueError):
            choices_text = ", ".join(member.value for member in hint)
            raise ValueError(f"must be one of: {choices_text}") from None
    raise ValueError(f"unsupported type {getattr(hint, '__name__', hint)}")


class ExecutionSettings(Settings):
    sync_workers: int = 8
    sync_queue: int = 64
    request_timeout: float = 30.0
    max_body_bytes: int = 1024 * 1024
    max_query_bytes: int = 8192
    max_header_bytes: int = 32768
    max_streams: int = 64
    stream_idle_timeout: float | None = None
    sse_keepalive: float = 15.0
    max_websockets: int = 1000
    ws_max_message_bytes: int = 1024 * 1024
    ws_queue: int = 64
    ws_ping_interval: float | None = 20.0
    ws_pong_timeout: float = 20.0
    ws_close_timeout: float = 5.0

    def validate(self) -> None:
        if self.sync_workers < 1 or self.sync_queue < 0:
            raise ValueError("sync_workers must be >= 1 and sync_queue >= 0")
        if self.request_timeout <= 0:
            raise ValueError("request_timeout must be positive")
        self._validate_streams()
        self._validate_websockets()
        if not 1 <= self.max_body_bytes <= MAX_BODY_LIMIT:
            raise ValueError(f"max_body_bytes must be 1 to {MAX_BODY_LIMIT}")
        if not 1 <= self.max_query_bytes <= MAX_REQUEST_INPUT_BYTES:
            raise ValueError(f"max_query_bytes must be 1 to {MAX_REQUEST_INPUT_BYTES}")
        if not 1 <= self.max_header_bytes <= MAX_REQUEST_INPUT_BYTES:
            raise ValueError(f"max_header_bytes must be 1 to {MAX_REQUEST_INPUT_BYTES}")
        if self.sync_workers > MAX_SYNC_WORKERS:
            raise ValueError(f"sync_workers must be at most {MAX_SYNC_WORKERS}")

    def _validate_websockets(self) -> None:
        if self.max_websockets < 1 or self.ws_queue < 1:
            raise ValueError("max_websockets and ws_queue must be at least 1")
        if not 1 <= self.ws_max_message_bytes <= MAX_BODY_LIMIT:
            raise ValueError(f"ws_max_message_bytes must be 1 to {MAX_BODY_LIMIT}")
        for value in (
            self.ws_ping_interval,
            self.ws_pong_timeout,
            self.ws_close_timeout,
        ):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError("ws_* timeouts must be positive and finite")

    def _validate_streams(self) -> None:
        if self.max_streams < 1:
            raise ValueError("max_streams must be at least 1")
        for value in (self.stream_idle_timeout, self.sse_keepalive):
            if value is not None and (not math.isfinite(value) or value <= 0):
                raise ValueError(
                    "stream_idle_timeout and sse_keepalive must be positive and finite"
                )


class LifecycleSettings(Settings):
    startup_timeout: float = 30.0
    shutdown_timeout: float = 10.0

    def validate(self) -> None:
        for value in (self.startup_timeout, self.shutdown_timeout):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("timeouts must be positive and finite")


class EventsSettings(Settings):
    """Limits of the typed event handlers (see ``hinoki.events``): the time one
    handler may take, how many handlers one event and phase may have, and how
    deep a handler that emits events may nest."""

    handler_timeout: float = 5.0
    max_handlers: int = 16
    max_depth: int = 4

    def validate(self) -> None:
        if not math.isfinite(self.handler_timeout) or self.handler_timeout <= 0:
            raise ValueError("handler_timeout must be positive and finite")
        if self.max_handlers < 1 or self.max_depth < 1:
            raise ValueError("max_handlers and max_depth must be at least 1")


class JsonFormatter(logging.Formatter):
    """One JSON object per line: time, level, logger, message, exception."""

    def __init__(self, include_request_id: bool = False) -> None:
        super().__init__()
        self.include_request_id = include_request_id

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        if self.include_request_id:
            rid = getattr(record, "hinoki_request_id", None)
            if rid is not None:
                entry["request_id"] = rid
        return jsontext.dumps(entry, default=str)


class _RequestIdFilter(logging.Filter):
    """Attach the active request ID to Hinoki-owned log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.hinoki_request_id = request_id.get()
        return True


class _TextFormatter(logging.Formatter):
    """Append the request ID only when the record was emitted in a request."""

    def __init__(self, fmt: str, include_request_id: bool = False) -> None:
        super().__init__(fmt)
        self.include_request_id = include_request_id

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        rid = getattr(record, "hinoki_request_id", None)
        if self.include_request_id and rid is not None:
            return f"{rendered} request_id={rid}"
        return rendered


class StderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to whatever ``sys.stderr`` is at the moment of each record."""

    def __init__(self) -> None:
        logging.Handler.__init__(self)

    @property
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:  # the base class assigns it; ignore
        pass


class LoggingSettings(Settings):
    level: Literal["debug", "info", "warning", "error", "critical"] = "info"
    format: Literal["text", "json"] = "text"
    include_request_id: bool = False
    config: str | None = None

    HANDLER: ClassVar[str] = "hinoki-settings"

    def validate(self) -> None:
        if self.config is not None and ":" not in self.config:
            raise ValueError("config must be 'module:attribute'")

    def custom_config(self) -> dict[str, Any] | None:
        """The ``logging.config.dictConfig`` mapping ``config`` names (called first
        when it is a function), with ``disable_existing_loggers`` off unless the
        mapping says otherwise."""
        if self.config is None:
            return None
        found = load_target(self.config)
        if callable(found):
            found = found()
        if not isinstance(found, Mapping):
            raise TypeError(f"{self.config} must be a logging dictConfig mapping")
        return {"disable_existing_loggers": False, **found}

    def apply(self) -> None:
        """Configure the ``hinoki`` logger tree (not the root logger), then apply
        ``config`` if set; safe to call again, it replaces its own handler."""
        logger = logging.getLogger("hinoki")
        for handler in list(logger.handlers):
            if getattr(handler, "name", "") == self.HANDLER:
                logger.removeHandler(handler)
        handler = StderrHandler()
        handler.name = self.HANDLER
        if self.include_request_id:
            handler.addFilter(_RequestIdFilter())
        handler.setFormatter(
            JsonFormatter(include_request_id=self.include_request_id)
            if self.format == "json"
            else _TextFormatter(
                "%(asctime)s %(levelname)s %(name)s: %(message)s",
                include_request_id=self.include_request_id,
            )
        )
        logger.addHandler(handler)
        logger.setLevel(self.level.upper())
        custom = self.custom_config()
        if custom is not None:
            logging.config.dictConfig(custom)


class DocsContact(Settings):
    """``info.contact`` of the OpenAPI document."""

    name: str | None = None
    url: str | None = None
    email: str | None = None


class DocsLicense(Settings):
    """``info.license``: a ``name`` and, at most, one of ``identifier`` or ``url``."""

    name: str | None = None
    identifier: str | None = None
    url: str | None = None


class DocsBrand(Settings):
    """Branding of the OpenAPI document and the bundled viewers (``docs.brand.*``).

    Every field is optional and a brand with none set changes nothing. ``logo``,
    ``favicon`` and ``css`` are paths of the same site (``/static/logo.svg``),
    never another origin. See ``docs/openapi.md``."""

    title: str | None = None
    logo: str | None = None
    logo_background: str | None = None
    favicon: str | None = None
    accent_color: str | None = None
    font_family: str | None = None
    css: str | None = None
    footer: str | None = None
    description_markdown: str | None = None
    contact: DocsContact = dataclasses.field(default_factory=DocsContact)
    license: DocsLicense = dataclasses.field(default_factory=DocsLicense)


class DocsSettings(Settings):
    title: str = "Hinoki API"
    version: str = "0.1.0"
    openapi_url: str | None = None
    docs_url: str | None = None
    redoc_url: str | None = None
    llms_url: str | None = None
    openapi_version: Literal["3.1", "3.2"] = "3.2"
    brand: DocsBrand = dataclasses.field(default_factory=DocsBrand)


class DatabaseEngine(StrEnum):
    """The backend that ``DatabaseSettings.engine`` selects."""

    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"
    MYSQL = "mysql"
    MARIADB = "mariadb"


LOCAL_DATABASE_URL = "sqlite://./.hinoki/local.sqlite3"
DATABASE_FIELDS = ("name", "user", "password", "host", "port", "options")
MAX_DATABASE_PORT = 65535
DATABASE_SENSITIVE_OPTION_PARTS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "credential",
)
DATABASE_IDENTITY_OPTIONS = frozenset(
    {"user", "username", "host", "hostaddr", "port", "dbname", "database", "socket"}
)


class DatabaseSettings(Settings):
    """Set either ``url`` or ``engine`` with its connection fields; with
    neither, the database is local SQLite at ``.hinoki/local.sqlite3``.

    ``name`` is the database name, or the file path for SQLite. ``options`` are
    ``key=value`` pairs passed in the URL query, such as ``sslmode=verify-full``.
    With ``engine``, ``url`` holds the URL built from the fields.
    """

    url: Secret = dataclasses.field(default_factory=lambda: Secret(LOCAL_DATABASE_URL))
    engine: DatabaseEngine | None = None
    name: str = ""
    user: str = ""
    password: Secret | None = None
    host: str = ""
    port: int | None = None
    options: tuple[str, ...] = ()
    max_size: int = 10
    # The key ring of ``field(encrypted=True)`` columns, the sealing key first.
    encryption_keys: Secret | tuple[Secret, ...] | None = None
    # The keys of ``field(hash_of=...)`` columns, the writing key first.
    hash_keys: Secret | tuple[Secret, ...] | None = None

    def validate(self) -> None:
        if self.encryption_keys is not None:
            DataKeyRing.parse(self.encryption_keys)
        if self.hash_keys is not None:
            DataKeyRing.parse(self.hash_keys)
        if self.max_size < 1:
            raise ValueError("max_size must be >= 1")
        fields = [name for name in DATABASE_FIELDS if self.field_is_set(name)]
        if self.engine is None:
            if fields:
                raise ValueError(f"{', '.join(fields)} need engine")
            return
        self.check_engine()
        if self.engine is DatabaseEngine.SQLITE:
            self.check_sqlite_fields(fields)
        else:
            self.check_server_fields()
        object.__setattr__(self, "url", BuiltDatabaseURL(self.built_url(self.engine)))

    def check_engine(self) -> None:
        if not isinstance(self.engine, DatabaseEngine):
            raise TypeError("engine must be a settings.DatabaseEngine member")
        explicit = not isinstance(self.url, BuiltDatabaseURL)
        if explicit and self.url.reveal() != LOCAL_DATABASE_URL:
            raise ValueError("set either url or engine with its fields, not both")
        if not self.name:
            raise ValueError("engine needs name (the database, or the SQLite file)")

    def check_sqlite_fields(self, fields: list[str]) -> None:
        server_only = [name for name in fields if name != "name"]
        if server_only:
            raise ValueError(f"sqlite takes only name; remove {', '.join(server_only)}")
        if self.name == ":memory:" or "?" in self.name or "#" in self.name:
            raise ValueError("sqlite name must be a file path")

    def check_server_fields(self) -> None:
        if self.port is not None and not 1 <= self.port <= MAX_DATABASE_PORT:
            raise ValueError("port must be between 1 and 65535")
        socket = self.host.startswith("/") and self.engine is DatabaseEngine.POSTGRESQL
        if not socket and any(char in self.host for char in "/?#@ \t"):
            raise ValueError("host must be a host name or address")
        self.check_options()

    def check_options(self) -> None:
        for option in self.options:
            key, separator, _ = option.partition("=")
            normalized = key.strip().lower().replace("-", "_")
            sensitive = any(
                part in normalized for part in DATABASE_SENSITIVE_OPTION_PARTS
            )
            if (
                not separator
                or not key
                or key != key.strip()
                or sensitive
                or normalized in DATABASE_IDENTITY_OPTIONS
            ):
                raise ValueError(
                    "options must be key=value pairs and cannot contain credentials "
                    "or override connection fields"
                )

    def field_is_set(self, name: str) -> bool:
        value = getattr(self, name)
        if isinstance(value, Secret):
            return value.reveal() != ""
        return value is not None and value not in ("", ())

    def built_url(self, engine: DatabaseEngine) -> str:
        if engine is DatabaseEngine.SQLITE:
            return f"sqlite://{self.name}"
        userinfo = quote(self.user, safe="")
        if self.field_is_set("password"):
            userinfo += ":" + quote(
                typing.cast(Secret, self.password).reveal(), safe=""
            )
        return (
            f"{engine.value}://{userinfo + '@' if userinfo else ''}{self.url_host()}"
            f"{f':{self.port}' if self.port is not None else ''}"
            f"/{quote(self.name, safe='')}{self.url_query()}"
        )

    def url_host(self) -> str:
        host = self.host or "localhost"
        if host.startswith("/"):  # a PostgreSQL Unix-socket directory
            return quote(host, safe="")
        if ":" in host and not host.startswith("["):
            return f"[{host}]"
        return host

    def url_query(self) -> str:
        query = "&".join(
            "{}={}".format(*(quote(part, safe="/") for part in item.split("=", 1)))
            for item in self.options
        )
        return f"?{query}" if query else ""


class BuiltDatabaseURL(Secret):
    """The URL ``DatabaseSettings`` built from its fields; rebuilt on revalidation."""

    __slots__ = ()


class ServerSettings(Settings):
    """How ``hinoki serve`` and ``dev`` run the application. ``serve`` applies
    these; they do nothing when another runner starts the app.

    ``server`` picks Kiso, Hinoki's Rust server (the default), or Granian.
    ``interface`` is how the server calls the target: ``asgi`` (a Hinoki
    application) or ``wsgi`` (a WSGI callable, such as a ``WSGIAdapter``); the
    ``--interface`` flag overrides it.
    ``access_log``
    prints one line per request on either server; unset, ``hinoki dev`` logs and
    ``hinoki serve`` does not, and ``True`` or ``False`` decides for both.
    ``access_log_format`` (Rust server only: ``pretty``, ``plain``, ``json`` or
    ``logger``) chooses how a line looks; unset, it is ``pretty`` on a colour
    terminal and ``plain`` otherwise, and setting it turns the log on unless
    ``access_log`` is ``False``. ``json`` writes one object per line with an RFC
    3339 UTC ``time``; ``logger`` sends each to the ``hinoki.access`` logger.
    ``access_log_skip`` (Rust server only) lists paths the log leaves out, such
    as health checks: exact, or a prefix when the entry ends with ``*``.
    ``access_log_slow_ms`` keeps only answers at least that slow. Both always
    keep failures (status 400 and up). ``recent_requests`` (Rust server only) is a
    file that also receives each record as JSON, for ``hinoki mcp``'s
    ``recent_requests`` tool. ``server_timing`` (Rust server only) adds a
    ``Server-Timing`` header with the time taken and the serving lane: unset
    means in ``hinoki dev`` only.
    ``sighup`` (Rust server only; ``hinoki serve``, where the system has
    ``SIGHUP``) says what the signal does: ``"reload"``, which is also what unset
    means, replaces the workers one at a time with new processes that import the
    code and read the settings again, ``"stop"`` stops the server.
    ``reuse_port`` (Rust server only; Linux only, unset means automatic for
    multi-worker ``hinoki serve`` on a non-zero port) lets each worker bind its
    own ``SO_REUSEPORT`` socket instead of sharing one listening descriptor;
    ``False`` forces the shared descriptor everywhere.
    ``forwarded_headers`` picks the one header family a peer in ``trusted_proxies``
    is read from: ``"x-forwarded"`` (default) or the RFC 7239 ``"forwarded"``,
    whose unacceptable value answers ``400 bad_forwarded``.
    ``lossy_query`` decodes a query string that is not valid UTF-8 (a stray
    ``%ff``, or non-ASCII bytes) with U+FFFD in place of the bad bytes instead of
    answering ``400 invalid_query``; it is a per-process setting read when the
    worker starts, and form bodies stay strict.
    ``max_connections``, ``header_read_timeout``,
    ``body_read_timeout``, ``write_timeout``, ``native_dispatch`` and
    ``access_log_format``, ``access_log_skip`` and ``access_log_slow_ms`` belong to
    the Rust server (``None`` keeps its default). ``hinoki serve`` refuses a
    setting the chosen server cannot honour. ``tls_cert_file`` and
    ``tls_key_file`` (PEM files, set together) serve HTTPS on either server;
    ``http2`` adds HTTP/2 to it (ALPN ``h2``, TLS only, off by default).
    ``native_dispatch`` (unset means on)
    lets the Rust server run the ``async def`` handlers it can prove safe
    without an asyncio task; ``False`` keeps every handler in one.
    ``runtime_threads`` sizes the Tokio runtime of each worker; unset means 2 on
    Kiso and 1 under Granian and WSGI.
    """

    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1
    runtime_threads: int | None = None
    backlog: int = 1024
    access_log: bool | None = None
    access_log_format: Literal["pretty", "plain", "json", "logger"] | None = None
    access_log_skip: tuple[str, ...] | None = None
    access_log_slow_ms: float | None = None
    recent_requests: str | None = None
    server_timing: bool | None = None
    sighup: Literal["reload", "stop"] | None = None
    reuse_port: bool | None = None
    trusted_proxies: tuple[str, ...] = ()
    trust_forwarded_host: bool = False
    forwarded_headers: Literal["x-forwarded", "forwarded"] = "x-forwarded"
    request_id_header: str = "x-request-id"
    trust_request_id: bool = False
    lossy_query: bool = False
    server: Literal["granian", "kiso"] = "kiso"
    interface: Literal["asgi", "wsgi"] = "asgi"
    max_connections: int | None = None
    header_read_timeout: float | None = None
    body_read_timeout: float | None = None
    write_timeout: float | None = None
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    http2: bool = False
    native_dispatch: bool | None = None

    def runtime_thread_count(self, default: int) -> int:
        """``runtime_threads``, or ``default`` (the server's own) when unset."""
        return default if self.runtime_threads is None else self.runtime_threads

    def validate(self) -> None:
        if not 0 < self.port < MAX_PORT:
            raise ValueError("port must be 1 to 65535")
        if not 0 < self.workers <= MAX_WORKERS or (
            self.runtime_threads is not None and self.runtime_threads < 1
        ):
            raise ValueError(f"workers 1 to {MAX_WORKERS}, runtime_threads >= 1")
        if self.backlog < 1:
            raise ValueError("backlog must be positive")
        for proxy in self.trusted_proxies:
            if "%" in proxy:
                raise ValueError(
                    "trusted_proxies entries cannot carry an IPv6 zone id "
                    f"({proxy!r}); list the address without '%zone'"
                )
            try:
                ipaddress.ip_network(proxy, strict=False)
            except ValueError as exc:
                raise ValueError(
                    "trusted_proxies entries must be IP addresses or CIDRs"
                ) from exc
        self.validate_forwarded_host()
        self.validate_rust_limits()
        self.validate_access_log()
        self.validate_tls()
        if TOKEN.fullmatch(self.request_id_header) is None:
            raise ValueError("request_id_header must be an HTTP token")
        request_id_header = self.request_id_header.lower()
        if (
            request_id_header in REQUEST_ID_HEADER_CONFLICTS
            and request_id_header != "x-request-id"
        ) or request_id_header.startswith("access-control-"):
            raise ValueError("request_id_header conflicts with a framework header")

    def validate_rust_limits(self) -> None:
        if self.max_connections is not None and not (
            0 < self.max_connections <= MAX_CONNECTIONS
        ):
            raise ValueError(f"max_connections must be 1 to {MAX_CONNECTIONS}")
        for name in ("header_read_timeout", "body_read_timeout", "write_timeout"):
            value = getattr(self, name)
            if value is not None and not 0 < value <= MAX_READ_TIMEOUT:
                raise ValueError(
                    f"{name} must be above 0 and at most {MAX_READ_TIMEOUT}"
                )

    def validate_forwarded_host(self) -> None:
        if self.trust_forwarded_host and not self.trusted_proxies:
            raise ValueError(
                "server.trust_forwarded_host needs server.trusted_proxies: only a "
                "listed proxy may name the host"
            )

    def validate_access_log(self) -> None:
        slow = self.access_log_slow_ms
        if slow is not None and not 0 <= slow <= MAX_READ_TIMEOUT * 1000:
            raise ValueError("access_log_slow_ms must be a number of milliseconds >= 0")
        for rule in self.access_log_skip or ():
            if not rule.startswith("/"):
                raise ValueError(f"access_log_skip entries start with '/': {rule!r}")

    def validate_tls(self) -> None:
        if (self.tls_cert_file is None) != (self.tls_key_file is None):
            raise ValueError("tls_cert_file and tls_key_file must be set together")
        if self.http2 and self.tls_cert_file is None:
            raise ValueError("http2 needs TLS: set tls_cert_file and tls_key_file")
        for name in ("tls_cert_file", "tls_key_file"):
            path = getattr(self, name)
            if path is not None and not Path(path).is_file():
                raise ValueError(f"{name} is not a file: {path}")

    def conflicts(self, server: str | None = None) -> list[str]:
        """The settings that ``server`` (default: this group's) cannot honour."""
        if (server or self.server) == "kiso":
            return []
        return [name for name in KISO_ONLY if getattr(self, name) is not None]

    def logs_access(self, dev: bool) -> bool:
        """Whether requests are logged: ``access_log`` if set, else when a format
        is chosen or in ``dev``."""
        if self.access_log is not None:
            return self.access_log
        return dev or self.access_log_format is not None


class FrameOptions(StrEnum):
    """Values accepted by the ``X-Frame-Options`` response policy."""

    DENY = "deny"
    SAMEORIGIN = "sameorigin"


class ReferrerPolicy(StrEnum):
    """Values accepted by the ``Referrer-Policy`` response policy."""

    NO_REFERRER = "no-referrer"
    NO_REFERRER_WHEN_DOWNGRADE = "no-referrer-when-downgrade"
    SAME_ORIGIN = "same-origin"
    ORIGIN = "origin"
    STRICT_ORIGIN = "strict-origin"
    ORIGIN_WHEN_CROSS_ORIGIN = "origin-when-cross-origin"
    STRICT_ORIGIN_WHEN_CROSS_ORIGIN = "strict-origin-when-cross-origin"
    UNSAFE_URL = "unsafe-url"


class SecurityHeader(StrEnum):
    """The policy headers Hinoki adds to its answers, by lowercase wire name:
    the names an exclusion (``security.excluded_headers``, ``Mount``) accepts."""

    X_FRAME_OPTIONS = "x-frame-options"
    REFERRER_POLICY = "referrer-policy"
    X_CONTENT_TYPE_OPTIONS = "x-content-type-options"
    STRICT_TRANSPORT_SECURITY = "strict-transport-security"


def security_headers_of(names: object, label: str) -> tuple[SecurityHeader, ...]:
    """``names`` as distinct ``SecurityHeader`` values; a bare string, an
    unknown name or a repeated one is refused."""
    if isinstance(names, str | bytes) or not isinstance(names, Iterable):
        raise TypeError(f"{label} must be a sequence of security header names")
    found: list[SecurityHeader] = []
    for name in names:
        if not isinstance(name, str) or name not in SecurityHeader:
            known = ", ".join(header.value for header in SecurityHeader)
            raise ValueError(f"{label} accepts only: {known}")
        header = SecurityHeader(name)
        if header in found:
            raise ValueError(f"{label} names a header twice")
        found.append(header)
    return tuple(found)


class CookieFormat(StrEnum):
    """How ``Response.set_cookie`` and ``Response.delete_cookie`` write the
    ``Set-Cookie`` header."""

    STANDARD = "standard"
    DJANGO = "django"


class ResponseSettings(Settings):
    """The byte-level form of what Hinoki sends.

    Every field defaults to what Hinoki always wrote. The JSON fields apply to
    the answers of routes that have no renderers of their own, and to error
    bodies; a route or an application that lists its own ``renderers`` keeps
    them as given."""

    cookie_format: CookieFormat = CookieFormat.STANDARD
    datetime_utc: Literal["+00:00", "Z"] = "+00:00"
    datetime_precision: Literal["us", "ms"] = "us"
    datetime_normalize_utc: bool = False
    json_separators: Literal["compact", "spaced"] = "compact"
    ensure_ascii: bool = False
    json_charset: bool = False

    def validate(self) -> None:
        if not isinstance(self.cookie_format, CookieFormat):
            raise ValueError("cookie_format must be a CookieFormat value")
        self.json_renderer()

    def json_renderer(self) -> JSONRenderer | None:
        """The renderer that writes these JSON options, or ``None`` when every
        one is at its default (the stock renderer then writes the answer)."""
        renderer = JSONRenderer(
            datetime_utc=self.datetime_utc,
            datetime_precision=self.datetime_precision,
            datetime_normalize_utc=self.datetime_normalize_utc,
            json_separators=self.json_separators,
            ensure_ascii=self.ensure_ascii,
            json_charset=self.json_charset,
        )
        return None if is_default_json_renderer(renderer) else renderer


_WEB_ORIGIN = re.compile(
    r"https?://(?:\[(?P<ipv6>[0-9a-f:.]+)\]|[a-z0-9_-]+(?:\.[a-z0-9_-]+)*)"
    r"(?::(?P<port>[1-9][0-9]{0,4}))?"
)


def _is_web_origin(entry: str) -> bool:
    """Whether a browser can send ``entry`` as an ``Origin`` header."""
    found = _WEB_ORIGIN.fullmatch(entry.lower())
    if found is None or int(found["port"] or 1) >= MAX_PORT:
        return False
    return found["ipv6"] is None or _is_shortest_ipv6(found["ipv6"])


def _is_shortest_ipv6(address: str) -> bool:
    try:
        return ipaddress.IPv6Address(address).compressed == address
    except ValueError:
        return False


class SecuritySettings(Settings):
    """Browser response protections and an optional HTTPS redirect."""

    redirect_https: bool = False
    hsts_seconds: int = 0
    hsts_include_subdomains: bool = False
    hsts_preload: bool = False
    frame_options: FrameOptions | None = FrameOptions.SAMEORIGIN
    referrer_policy: ReferrerPolicy = ReferrerPolicy.SAME_ORIGIN
    # Left out of every answer, unless a ``Mount`` or a status rule says otherwise.
    excluded_headers: tuple[SecurityHeader, ...] = ()
    # Answers with one of these statuses leave out ``status_excluded_headers``
    # instead, whatever the global or ``Mount`` exclusion.
    status_exclusions: tuple[int, ...] = ()
    status_excluded_headers: tuple[SecurityHeader, ...] = ()
    # Left out of ``400 disallowed_host`` refusals only, instead of status or
    # global exclusions; valid API ``400`` answers keep their configured headers.
    host_refusal_excluded_headers: tuple[SecurityHeader, ...] = ()
    # Other origins (``scheme://host[:port]``) whose unsafe requests may use a
    # cookie credential. A session still needs its CSRF token.
    trusted_origins: tuple[str, ...] = ()

    def validate(self) -> None:
        self._check_exclusions()
        if not all(map(_is_web_origin, self.trusted_origins)):
            raise ValueError(
                "trusted_origins entries must look like https://host[:port]"
            )
        if self.frame_options is not None and not isinstance(
            self.frame_options, FrameOptions
        ):
            raise ValueError("frame_options must be a FrameOptions value or None")
        if not isinstance(self.referrer_policy, ReferrerPolicy):
            raise ValueError("referrer_policy must be a ReferrerPolicy value")
        if not 0 <= self.hsts_seconds <= HSTS_MAX_SECONDS:
            raise ValueError("hsts_seconds must be between 0 and 63072000")
        if self.hsts_seconds == 0 and (
            self.hsts_include_subdomains or self.hsts_preload
        ):
            raise ValueError("HSTS subdomain and preload options require hsts_seconds")
        if self.hsts_preload and (
            not self.hsts_include_subdomains
            or self.hsts_seconds < HSTS_PRELOAD_MIN_SECONDS
        ):
            raise ValueError(
                "hsts_preload requires include_subdomains and at least 31536000 seconds"
            )

    def _check_exclusions(self) -> None:
        for name in (
            "excluded_headers",
            "status_excluded_headers",
            "host_refusal_excluded_headers",
        ):
            object.__setattr__(
                self, name, security_headers_of(getattr(self, name), name)
            )
        statuses = self.status_exclusions
        if not isinstance(statuses, tuple) or not all(
            type(status) is int and MIN_STATUS <= status <= MAX_STATUS
            for status in statuses
        ):
            raise ValueError("status_exclusions must be status codes from 100 to 599")
        if len(set(statuses)) != len(statuses):
            raise ValueError("status_exclusions names a status twice")
        if self.status_excluded_headers and not statuses:
            raise ValueError("status_excluded_headers needs status_exclusions")


MAX_STAGE_ENTRIES = 100_000
MAX_STAGE_BYTES = 2**34


class AdminSettings(Settings):
    """The admin site: the secret (or signing/verification key ring) that keys
    its CSRF tokens and the rules of its own users' sessions and passwords."""

    secret: Secret | tuple[Secret, ...] | None = None
    session_hours: int = 12  # a session ends this long after sign-in, whatever else
    idle_minutes: int = 120  # ... or this long after its last request
    min_password_length: int = 12
    theme: str | None = None  # a theme name or directory for an Admin that names none
    # A directory every worker can read and write, for the staged confirmations and
    # action outcomes of an Admin that names none (the default stays per worker).
    stage_dir: str | None = None
    stage_max_entries: int = 128
    stage_max_bytes: int = 32 * 1024 * 1024
    # Second factor (TOTP and recovery codes) of the admin's own users. ``mfa_keys``
    # is the key ring that encrypts the TOTP secrets: ``<key id>:<32 bytes, URL-safe
    # base64>``, the first key encrypts and all of them decrypt (see the admin guide).
    mfa_required: bool = False
    mfa_keys: Secret | tuple[Secret, ...] | None = None
    mfa_pending_minutes: int = 10  # a password-only session, and a pending enrolment
    mfa_recent_minutes: int = 15  # how recent a sign-in must be to turn MFA on

    def validate(self) -> None:
        self.validate_mfa()
        if not 1 <= self.stage_max_entries <= MAX_STAGE_ENTRIES:
            raise ValueError("stage_max_entries must be between 1 and 100000")
        if not 1 <= self.stage_max_bytes <= MAX_STAGE_BYTES:
            raise ValueError("stage_max_bytes must be between 1 and 17179869184")
        if self.theme is not None:
            # Circular: hinoki.ui imports this module.
            from hinoki.ui.theme_sources import choose  # noqa: PLC0415

            choose(self.theme, "the admin.theme setting")
        if self.secret is not None:
            items = self.secret if isinstance(self.secret, tuple) else (self.secret,)
            if not all(isinstance(item, Secret) for item in items):
                raise TypeError("secret must be a Secret or a sequence of Secret")
            secret_keys(self.secret, min_bytes=MIN_SECRET, label="secret")
        if not 1 <= self.session_hours <= MAX_SESSION_HOURS:
            raise ValueError(f"session_hours must be between 1 and {MAX_SESSION_HOURS}")
        if not 1 <= self.idle_minutes <= self.session_hours * 60:
            raise ValueError("idle_minutes must be between 1 and session_hours * 60")
        if not MIN_PASSWORD_LENGTH <= self.min_password_length <= MAX_PASSWORD_LENGTH:
            raise ValueError(
                f"min_password_length must be between {MIN_PASSWORD_LENGTH} "
                f"and {MAX_PASSWORD_LENGTH}"
            )

    def validate_mfa(self) -> None:
        if self.mfa_keys is not None:
            KeyRing.parse(self.mfa_keys)
        if self.mfa_required and self.mfa_keys is None:
            raise ValueError(
                "mfa_required needs mfa_keys: the key ring for TOTP secrets"
            )
        if not 1 <= self.mfa_pending_minutes <= MAX_MFA_MINUTES:
            raise ValueError(
                f"mfa_pending_minutes must be between 1 and {MAX_MFA_MINUTES}"
            )
        if not 1 <= self.mfa_recent_minutes <= MAX_MFA_MINUTES:
            raise ValueError(
                f"mfa_recent_minutes must be between 1 and {MAX_MFA_MINUTES}"
            )


class PaginationSettings(Settings):
    """Defaults for ``PageNumberPagination`` and ``CursorPagination`` that an
    action does not set itself. ``cursor_secret`` (at least 32 bytes) signs
    cursors; ``cursor_ttl_seconds`` makes them expire (``None``: they do not)."""

    page_size: int = 20
    max_page_size: int = 100
    cursor_secret: Secret | None = None
    cursor_ttl_seconds: int | None = None

    def validate(self) -> None:
        if not 1 <= self.page_size <= self.max_page_size:
            raise ValueError("need 1 <= page_size <= max_page_size")
        if self.cursor_secret is not None and (
            len(self.cursor_secret.reveal().encode()) < MIN_CURSOR_SECRET
        ):
            raise ValueError(f"cursor_secret needs at least {MIN_CURSOR_SECRET} bytes")
        if self.cursor_ttl_seconds is not None and self.cursor_ttl_seconds < 1:
            raise ValueError("cursor_ttl_seconds must be positive")


def is_host_pattern(entry: str) -> bool:
    """``*``, a host name, ``.domain`` (the domain and its subdomains) or an IP
    address; never a scheme, port or path."""
    return core.is_host_pattern(entry)


class CorsSettings(Settings):
    """Which browser origins may read responses. Off while ``origins`` is empty."""

    origins: tuple[str, ...] = ()
    methods: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "QUERY")
    headers: tuple[str, ...] = ("authorization", "content-type")
    expose_headers: tuple[str, ...] = ()
    credentials: bool = False
    max_age: int = 600

    def validate(self) -> None:
        if ANY in self.origins and len(self.origins) > 1:
            raise ValueError("origins: '*' must be the only entry")
        if ANY in self.origins and self.credentials:
            raise ValueError("origins: '*' cannot be combined with credentials")
        if any(o != ANY and not core.is_valid_origin(o) for o in self.origins):
            raise ValueError("origins must look like scheme://host[:port], or be '*'")
        names = (*self.methods, *self.headers, *self.expose_headers)
        if any(not core.is_http_token_str(name) for name in names):
            raise ValueError("methods and headers must be HTTP token names")
        if not 0 <= self.max_age <= MAX_CORS_AGE:
            raise ValueError(f"max_age must be 0 to {MAX_CORS_AGE} seconds")


class CompressionSettings(Settings):
    """Response compression, done by Kiso only (it is ignored under another
    runner, and ``hinoki serve --server granian`` refuses ``enabled``).

    Off while ``enabled`` is false. ``encodings`` lists what the server offers in
    its order of preference (``br``, ``gzip``). Bodies known to be smaller than
    ``min_size`` bytes, types outside ``types`` (``type/subtype``, ``type/*`` or
    ``*/*+suffix``) and responses with ``cache-control: no-transform`` are sent
    as they are. ``event_streams`` also compresses ``text/event-stream`` and
    ``files`` compresses file responses. ``gzip_level`` is 1 to 9,
    ``brotli_quality`` 0 to 9, and ``max_concurrent`` bounds the compressions
    in progress in one worker: past it, answers go out uncompressed.
    """

    enabled: bool = False
    encodings: tuple[str, ...] = COMPRESSION_ENCODINGS
    min_size: int = 1024
    types: tuple[str, ...] = COMPRESSION_TYPES
    event_streams: bool = False
    files: bool = True
    gzip_level: int = 5
    brotli_quality: int = 4
    max_concurrent: int = 64

    def validate(self) -> None:
        if not self.encodings:
            raise ValueError("encodings needs at least one of br, gzip")
        if len(set(self.encodings)) != len(self.encodings) or not set(
            self.encodings
        ) <= set(COMPRESSION_ENCODINGS):
            raise ValueError("encodings: each of br and gzip at most once")
        if not 0 <= self.min_size <= MAX_COMPRESSION_MIN_SIZE:
            raise ValueError(f"min_size must be 0 to {MAX_COMPRESSION_MIN_SIZE} bytes")
        if any(not core.is_media_rule(rule) for rule in self.types):
            raise ValueError("types: type/subtype, type/* or */*+suffix")
        if not 1 <= self.gzip_level <= MAX_GZIP_LEVEL:
            raise ValueError("gzip_level must be 1 to 9")
        if not 0 <= self.brotli_quality <= MAX_BROTLI_QUALITY:
            raise ValueError("brotli_quality must be 0 to 9")
        if not 1 <= self.max_concurrent <= MAX_COMPRESSION_SLOTS:
            raise ValueError(f"max_concurrent must be 1 to {MAX_COMPRESSION_SLOTS}")

    def native_options(self) -> dict[str, object] | None:
        """What the Rust server takes, or ``None`` while compression is off."""
        if not self.enabled:
            return None
        return {
            "encodings": list(self.encodings),
            "min_size": self.min_size,
            "types": list(self.types),
            "event_streams": self.event_streams,
            "files": self.files,
            "gzip_level": self.gzip_level,
            "brotli_quality": self.brotli_quality,
            "max_concurrent": self.max_concurrent,
        }


class MetricsSettings(Settings):
    """Prometheus metrics, kept and served by Kiso only (they are ignored under
    another runner, and ``hinoki serve --server granian`` refuses ``listen``).

    Off while ``listen`` is unset. ``listen`` is the ``host:port`` of a
    dedicated listener (an IPv6 host goes in brackets) that serves only the
    exposition at ``path``; it never shares the application's port. A listener
    off the loopback needs ``allow`` (addresses or CIDRs of the peers that may
    scrape) or a ``token`` (the bearer token a scrape sends). ``buckets`` are the
    upper bounds, in seconds, of the duration histogram: 1 to 32 finite values,
    strictly increasing. With several workers each one writes a snapshot every
    ``snapshot_interval`` seconds and any worker's scrape reports them all, one
    series per ``worker`` label.
    """

    listen: str | None = None
    path: str = "/metrics"
    allow: tuple[str, ...] = ()
    token: Secret | None = None
    buckets: tuple[float, ...] = METRICS_BUCKETS
    snapshot_interval: float = 1.0

    def address(self) -> tuple[str, int] | None:
        """The host and port of ``listen``, or ``None`` while metrics are off."""
        if self.listen is None:
            return None
        host, _, port = self.listen.rpartition(":")
        return host.strip("[]"), int(port)

    def validate(self) -> None:
        if self.listen is not None:
            self.validate_listen()
        if not self.path.startswith("/") or any(c in self.path for c in "?# "):
            raise ValueError("path must start with '/' and have no query or space")
        for entry in self.allow:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError("allow entries must be IP addresses or CIDRs") from exc
        if self.token is not None and not self.token.reveal():
            raise ValueError("token must not be empty")
        valid = (
            1 <= len(self.buckets) <= MAX_METRICS_BUCKETS
            and all(math.isfinite(b) and b > 0 for b in self.buckets)
            and all(a < b for a, b in zip(self.buckets, self.buckets[1:], strict=False))
        )
        if not valid:
            raise ValueError(
                f"buckets: 1 to {MAX_METRICS_BUCKETS} positive, finite, "
                "strictly increasing seconds"
            )
        if not MIN_SNAPSHOT_INTERVAL <= self.snapshot_interval <= MAX_SNAPSHOT_INTERVAL:
            raise ValueError(
                f"snapshot_interval must be {MIN_SNAPSHOT_INTERVAL:g} to "
                f"{MAX_SNAPSHOT_INTERVAL:g} seconds"
            )

    def validate_listen(self) -> None:
        host, separator, port = (self.listen or "").rpartition(":")
        if (
            not separator
            or not host
            or not port.isdecimal()
            or not 0 < int(port) < MAX_PORT
        ):
            raise ValueError("listen must be host:port (an IPv6 host in brackets)")
        if not self.allow and self.token is None and not self.on_loopback(host):
            raise ValueError(
                "listen is not on the loopback: set allow (peer addresses or "
                "CIDRs) or token so the metrics are not open to everyone"
            )

    @staticmethod
    def on_loopback(host: str) -> bool:
        name = host.strip("[]")
        if name == "localhost":
            return True
        try:
            return ipaddress.ip_address(name).is_loopback
        except ValueError:
            return False

    def native_options(
        self,
        *,
        version: str,
        worker: int = 0,
        fd: int | None = None,
        directory: str | None = None,
    ) -> dict[str, object] | None:
        """What the Rust server takes, or ``None`` while metrics are off. With
        an inherited descriptor ``fd`` the worker serves on it; without one it
        binds ``listen``. ``directory`` is where the workers share snapshots."""
        address = self.address()
        if address is None:
            return None
        options: dict[str, object] = {
            "worker": worker,
            "version": version,
            "buckets": list(self.buckets),
            "path": self.path,
            "allow": list(self.allow),
            "snapshot_interval": self.snapshot_interval,
        }
        if self.token is not None:
            options["token"] = self.token.reveal()
        if fd is not None:
            options["fd"] = fd
        else:
            options["host"], options["port"] = address
        if directory is not None:
            options["dir"] = directory
        return options


class EmailBackend(StrEnum):
    """The delivery ``EmailSettings.backend`` selects."""

    SMTP = "smtp"
    CONSOLE = "console"
    MEMORY = "memory"


class EmailSecurity(StrEnum):
    """How ``EmailSettings`` secures the SMTP connection."""

    STARTTLS = "starttls"
    TLS = "tls"
    NONE = "none"


EMAIL_PORTS = {
    EmailSecurity.STARTTLS: 587,
    EmailSecurity.TLS: 465,
    EmailSecurity.NONE: 25,
}
EMAIL_INTEGER_RANGES = {
    "port": (1, MAX_DATABASE_PORT),
    "max_connections": (1, 64),
    "max_messages_per_connection": (1, 10_000),
    "retries": (0, 5),
    "max_recipients": (1, 1000),
    "max_message_bytes": (1024, 50 * 1024 * 1024),
    "max_attachments": (0, 100),
    "memory_capacity": (1, 100_000),
}
EMAIL_MAX_HOST = 253
EMAIL_MAX_SECONDS = 3600
EMAIL_DURATIONS = (
    "connect_timeout",
    "command_timeout",
    "data_timeout",
    "timeout",
    "pool_wait",
    "idle_timeout",
    "backoff_base",
    "backoff_max",
)


class EmailSettings(Settings):
    """Outbound email. ``backend`` has no default, so production never falls
    back to the console by accident: ``smtp`` delivers, ``console`` prints the
    rendered message (development) and ``memory`` keeps it in an outbox (tests).

    The SMTP fields apply to ``smtp`` only. ``port`` defaults to 587 for
    ``starttls``, 465 for ``tls`` and 25 for ``none``; ``security="none"`` to a
    host off the loopback needs ``allow_insecure``. ``username`` and ``password``
    go together; read the password from a ``*_FILE`` variable. ``tls_ca_file``
    adds PEM certificates to the bundled public roots (it does not replace them);
    certificates are always checked.
    ``default_sender`` is the From address of a message that sets none, and
    ``message_id_domain`` the domain of its ``Message-ID`` (default: the domain
    of ``default_sender``, else ``helo_name``, else ``localhost``). Durations are
    seconds, more than 0 and at most 3600: ``timeout`` bounds one whole
    ``send()`` including the wait for a
    connection and the retries, and must be at least ``connect_timeout``. With
    ``check_on_startup`` the worker connects and authenticates while starting,
    and a failure aborts the start. ``memory_capacity`` bounds the outbox.
    """

    backend: EmailBackend
    default_sender: str | None = None
    host: str = "localhost"
    port: int | None = None
    security: EmailSecurity = EmailSecurity.STARTTLS
    username: str | None = None
    password: Secret | None = None
    allow_insecure: bool = False
    tls_ca_file: str | None = None
    helo_name: str | None = None
    message_id_domain: str | None = None
    connect_timeout: float = 10.0
    command_timeout: float = 30.0
    data_timeout: float = 120.0
    timeout: float = 60.0
    max_connections: int = 4
    pool_wait: float = 5.0
    idle_timeout: float = 60.0
    max_messages_per_connection: int = 100
    retries: int = 2
    backoff_base: float = 0.5
    backoff_max: float = 5.0
    max_recipients: int = 100
    max_message_bytes: int = 10 * 1024 * 1024
    max_attachments: int = 20
    memory_capacity: int = 1000
    check_on_startup: bool = False

    def resolved_port(self) -> int:
        """``port``, or the default of ``security``."""
        return self.port if self.port is not None else EMAIL_PORTS[self.security]

    def validate(self) -> None:
        for name, kind in (("backend", EmailBackend), ("security", EmailSecurity)):
            try:
                object.__setattr__(self, name, kind(getattr(self, name)))
            except ValueError:
                raise ValueError(f"{name} is not a known value") from None
        if (self.username is None) != (self.password is None):
            raise ValueError("username and password must be set together")
        self.validate_server()
        self.validate_ranges()
        if self.timeout < self.connect_timeout:
            raise ValueError("timeout must be at least connect_timeout")
        if self.backoff_max < self.backoff_base:
            raise ValueError("backoff_max must be at least backoff_base")
        plaintext = self.security is EmailSecurity.NONE
        if (
            self.backend is EmailBackend.SMTP
            and plaintext
            and not self.allow_insecure
            and not MetricsSettings.on_loopback(self.host)
        ):
            raise ValueError(
                "security=none to a host off the loopback needs allow_insecure"
            )
        self.validate_names()

    def validate_server(self) -> None:
        if self.username == "":
            raise ValueError("username must not be empty")
        if (
            not self.host
            or len(self.host) > EMAIL_MAX_HOST
            or any(c.isspace() or not c.isprintable() for c in self.host)
        ):
            raise ValueError("host must be a host name or address")

    def validate_ranges(self) -> None:
        for name, (low, high) in EMAIL_INTEGER_RANGES.items():
            value = getattr(self, name)
            if value is not None and not low <= value <= high:
                raise ValueError(f"{name} must be {low} to {high}")
        for name in EMAIL_DURATIONS:
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 < value <= EMAIL_MAX_SECONDS:
                raise ValueError(
                    f"{name} must be more than 0 and at most "
                    f"{EMAIL_MAX_SECONDS} seconds"
                )

    def validate_names(self) -> None:
        """Have the native mailer judge the sender and the domains, so a bad
        value is a settings error at load, not a failure when a worker starts.
        The password and the CA file are left out of this check."""
        options = self.native_options()
        options.pop("tls_ca_file", None)
        if "password" in options:
            options["password"] = ""
        try:
            core.Mailer(options)
        except ValueError as error:
            raise ValueError(str(error).removeprefix("email: ")) from None

    def native_options(self) -> dict[str, object]:
        """What the native mailer takes. The password appears only here, in a
        dict the caller passes on and drops."""
        options: dict[str, object] = {
            "backend": self.backend.value,
            "max_recipients": self.max_recipients,
            "max_message_bytes": self.max_message_bytes,
            "max_attachments": self.max_attachments,
            "timeout": self.timeout,
        }
        if self.message_id_domain is not None:
            options["message_id_domain"] = self.message_id_domain
        if self.helo_name is not None:
            options["helo_name"] = self.helo_name
        if self.default_sender is not None:
            options["default_sender"] = self.default_sender
        if self.backend is EmailBackend.SMTP:
            options.update(self.smtp_options())
        return options

    def smtp_options(self) -> dict[str, object]:
        options: dict[str, object] = {
            "host": self.host,
            "port": self.resolved_port(),
            "security": self.security.value,
            "allow_insecure": self.allow_insecure,
            "connect_timeout": self.connect_timeout,
            "command_timeout": self.command_timeout,
            "data_timeout": self.data_timeout,
            "max_connections": self.max_connections,
            "pool_wait": self.pool_wait,
            "idle_timeout": self.idle_timeout,
            "max_messages_per_connection": self.max_messages_per_connection,
            "retries": self.retries,
            "backoff_base": self.backoff_base,
            "backoff_max": self.backoff_max,
        }
        if self.username is not None and self.password is not None:
            options["username"] = self.username
            options["password"] = self.password.reveal()
        if self.tls_ca_file is not None:
            options["tls_ca_file"] = self.tls_ca_file
        return options


CACHE_BACKENDS = ("memory", "database", "redis")
CACHE_MAX_SECONDS = 3600
CACHE_DEFAULT_MAX_BYTES = 64 * 1024 * 1024
CACHE_DEFAULT_MAX_ENTRIES = 10_000
CACHE_DEFAULT_POOL_SIZE = 8
CACHE_DEFAULT_TIMEOUT = 2.0


def positive_cache_limits(group: Settings, names: tuple[str, ...]) -> None:
    for name in names:
        value = getattr(group, name)
        if value is not None and value < 1:
            raise ValueError(f"{name} must be at least 1")


class MemoryCacheSettings(Settings):
    """The in-process cache. Unset fields take ``MemoryCache``'s defaults:
    10000 entries and 64 MiB."""

    max_entries: int | None = None
    max_bytes: int | None = None

    def validate(self) -> None:
        positive_cache_limits(self, ("max_entries", "max_bytes"))


class RedisCacheSettings(Settings):
    """The shared Redis cache. ``url`` is a secret and required for
    ``backend="redis"``. Unset fields take ``RedisCache``'s defaults: 8
    connections, a 2 second timeout and TLS from the URL scheme."""

    url: Secret | None = None
    pool_size: int | None = None
    timeout: float | None = None
    tls: bool | None = None

    def validate(self) -> None:
        positive_cache_limits(self, ("pool_size",))
        if self.timeout is not None and (
            not math.isfinite(self.timeout) or not 0 < self.timeout <= CACHE_MAX_SECONDS
        ):
            raise ValueError(
                f"timeout must be more than 0 and at most {CACHE_MAX_SECONDS} seconds"
            )
        if self.url is not None:
            # The native client parses the URL without connecting, and its
            # message never repeats the URL.
            try:
                core.RedisClient(self.url.reveal(), tls=self.tls)
            except ValueError as error:
                raise ValueError(f"url: {error}") from None


REDIS_MAX_POOL_SIZE = 64
REDIS_STARTUP_CHECKS = ("none", "ping")


class RedisSettings(Settings):
    """The application's Redis pool, installed as ``RedisModule``. ``url`` is a
    secret (``redis://`` or ``rediss://``) and required. ``pool_size`` bounds
    the connections per worker (1 to 64), ``timeout`` is the seconds for
    connecting, waiting for a connection and each command, and
    ``startup_check`` is ``none`` (a worker starts while Redis is down) or
    ``ping`` (it does not)."""

    url: Secret
    pool_size: int = CACHE_DEFAULT_POOL_SIZE
    timeout: float = CACHE_DEFAULT_TIMEOUT
    startup_check: Literal["none", "ping"] = "none"

    def validate(self) -> None:
        if not 1 <= self.pool_size <= REDIS_MAX_POOL_SIZE:
            raise ValueError(f"pool_size must be 1 to {REDIS_MAX_POOL_SIZE}")
        if not math.isfinite(self.timeout) or not 0 < self.timeout <= CACHE_MAX_SECONDS:
            raise ValueError(
                f"timeout must be more than 0 and at most {CACHE_MAX_SECONDS} seconds"
            )
        if self.startup_check not in REDIS_STARTUP_CHECKS:
            raise ValueError(
                f"startup_check must be one of {list(REDIS_STARTUP_CHECKS)}"
            )
        try:
            core.RedisClient(self.url.reveal())
        except ValueError as error:
            raise ValueError(f"url: {error}") from None


class CacheSettings(Settings):
    """The cache the application installs. ``backend`` is ``memory`` (default,
    per process: workers and hosts do not share it), ``database`` (the
    application's ``database`` group) or ``redis`` (shared; needs
    ``redis.url``). Each backend has its own group, and setting a field of a
    backend that is not selected is an error. ``max_value_bytes`` bounds one
    value on any backend; unset takes the backend's default (1 MiB). A custom
    ``Cache`` subclass is installed with ``modules=[CacheModule(MyCache())]``."""

    backend: Literal["memory", "database", "redis"] = "memory"
    max_value_bytes: int | None = None
    memory: MemoryCacheSettings = dataclasses.field(default_factory=MemoryCacheSettings)
    redis: RedisCacheSettings = dataclasses.field(default_factory=RedisCacheSettings)

    def validate(self) -> None:
        if self.backend not in CACHE_BACKENDS:
            raise ValueError(f"backend must be one of {list(CACHE_BACKENDS)}")
        positive_cache_limits(self, ("max_value_bytes",))
        stray = [
            f"{group}.{field.name}"
            for group in ("memory", "redis")
            if group != self.backend
            for field in dataclasses.fields(getattr(self, group))
            if getattr(getattr(self, group), field.name) is not None
        ]
        if stray:
            raise ValueError(
                f"{', '.join(stray)} do not apply to backend {self.backend}"
            )
        if self.backend == "redis" and self.redis.url is None:
            raise ValueError("redis.url is required when backend is redis")
        limit = self.memory.max_bytes or CACHE_DEFAULT_MAX_BYTES
        if (
            self.backend == "memory"
            and self.max_value_bytes is not None
            and self.max_value_bytes > limit
        ):
            raise ValueError("max_value_bytes must be within memory.max_bytes")


class AppSettings(Settings):
    """The built-in groups every application has; subclass to add your own."""

    execution: ExecutionSettings = dataclasses.field(default_factory=ExecutionSettings)
    lifecycle: LifecycleSettings = dataclasses.field(default_factory=LifecycleSettings)
    logging: LoggingSettings = dataclasses.field(default_factory=LoggingSettings)
    docs: DocsSettings = dataclasses.field(default_factory=DocsSettings)
    server: ServerSettings = dataclasses.field(default_factory=ServerSettings)
    pagination: PaginationSettings = dataclasses.field(
        default_factory=PaginationSettings
    )
    cors: CorsSettings = dataclasses.field(default_factory=CorsSettings)
    compression: CompressionSettings = dataclasses.field(
        default_factory=CompressionSettings
    )
    metrics: MetricsSettings = dataclasses.field(default_factory=MetricsSettings)
    events: EventsSettings = dataclasses.field(default_factory=EventsSettings)
    security: SecuritySettings = dataclasses.field(default_factory=SecuritySettings)
    response: ResponseSettings = dataclasses.field(default_factory=ResponseSettings)
    admin: AdminSettings = dataclasses.field(default_factory=AdminSettings)
    timezone: str = "UTC"
    debug: bool = False
    allowed_hosts: tuple[str, ...] = (ANY,)

    def validate(self) -> None:
        if not self.allowed_hosts:
            raise ValueError("allowed_hosts must name at least one host, or '*'")
        if ANY in self.allowed_hosts and len(self.allowed_hosts) > 1:
            raise ValueError("allowed_hosts: '*' must be the only entry")
        if self.security.redirect_https and ANY in self.allowed_hosts:
            raise ValueError("security.redirect_https requires explicit allowed_hosts")
        if not all(is_host_pattern(entry) for entry in self.allowed_hosts):
            raise ValueError(
                "allowed_hosts entries are host names, '.domain' or '*' "
                "(no scheme, port or path; an international name in its ASCII "
                "IDNA form)"
            )
        try:
            ZoneInfo(self.timezone)
        except (TypeError, ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("timezone must be a valid IANA timezone name") from exc

    def runtime_config(self) -> RuntimeConfig:
        return RuntimeConfig(
            sync_workers=self.execution.sync_workers,
            sync_queue=self.execution.sync_queue,
            request_timeout=self.execution.request_timeout,
            startup_timeout=self.lifecycle.startup_timeout,
            shutdown_timeout=self.lifecycle.shutdown_timeout,
            max_body_bytes=self.execution.max_body_bytes,
            max_query_bytes=self.execution.max_query_bytes,
            max_header_bytes=self.execution.max_header_bytes,
            max_streams=self.execution.max_streams,
            stream_idle_timeout=self.execution.stream_idle_timeout,
            sse_keepalive=self.execution.sse_keepalive,
            max_websockets=self.execution.max_websockets,
            ws_max_message_bytes=self.execution.ws_max_message_bytes,
            ws_queue=self.execution.ws_queue,
            ws_ping_interval=self.execution.ws_ping_interval,
            ws_pong_timeout=self.execution.ws_pong_timeout,
            ws_close_timeout=self.execution.ws_close_timeout,
        )
