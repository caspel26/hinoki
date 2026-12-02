"""The parity catalogue: cases, header rules and known divergences.

A catalogue is data. It is read from TOML or JSON, validated strictly (an
unknown key is an error), and nothing in it is executed: the only dynamic
values are ``{ env = "NAME", prefix = "..." }`` references, and the only text
sent to a database is a ``db.query`` the SQL guard accepted.
"""

from __future__ import annotations

import json
import math
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from hinoki.core import redact_outbound_header
from hinoki.outbound import check_host
from hinoki.parity.compare import DEFAULT_IGNORE, PROPERTIES, HeaderRules, parse_path
from hinoki.parity.dbrows import SqlRefused, guard
from hinoki.parity.redact import DEFAULT_QUERY_KEYS

VERSION = 1
MAX_CASES = 10_000
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_BODY_BYTES = 1024 * 1024
MIN_TIMEOUT = 1
MAX_TIMEOUT = 120
DEFAULT_TIMEOUT = 15
METHODS = ("GET", "HEAD", "OPTIONS", "QUERY", "POST", "PUT", "PATCH", "DELETE")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_METHOD_OVERRIDE_HEADERS = frozenset(
    {"x-http-method-override", "x-http-method", "x-method-override"}
)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASPECT = re.compile(
    r"status|body(?:-key-order|-decode|-property|-duplicate-keys)?|db(?:-[a-z-]+)?"
    r"|outbound|header|header(?::|-property:)[a-z0-9-]+"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class CatalogueError(ValueError):
    """The catalogue (or an option about it) is unusable; exit code 2."""


class _NoJson:
    def __repr__(self) -> str:
        return "NO_JSON"


NO_JSON = _NoJson()


@dataclass(frozen=True, slots=True)
class EnvRef:
    """A value read from the environment at run time, never stored in a file."""

    name: str
    prefix: str = ""

    def __repr__(self) -> str:
        return f"EnvRef({self.name!r})"


type Value = str | int | float | bool | EnvRef


@dataclass(frozen=True, slots=True)
class DbCheck:
    query: str
    params: tuple[Value, ...] = ()
    unordered: bool = False


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    method: str
    path: str
    source: str = ""
    query: tuple[tuple[str, Value], ...] = ()
    headers: tuple[tuple[str, Value], ...] = ()
    json: object = NO_JSON
    body: str | None = None
    timeout: float | None = None
    skip: str | None = None
    any_key_order: bool = False
    unordered: tuple[str, ...] = ()
    body_properties: tuple[tuple[str, str], ...] = ()
    raw: bool = False
    db: DbCheck | None = None


@dataclass(frozen=True, slots=True)
class Divergence:
    case: str
    id: str
    reason: str
    aspects: tuple[str, ...]

    def covers(self, aspect: str) -> bool:
        return any(
            aspect == entry or aspect.startswith((f"{entry}-", f"{entry}:"))
            for entry in self.aspects
        )


@dataclass(frozen=True, slots=True)
class Request:
    """One resolved request. Its header values may hold secrets."""

    method: str
    target: str
    host: str | None
    headers: tuple[tuple[str, str], ...]
    body: bytes | None
    timeout: float

    def __repr__(self) -> str:
        return f"Request({self.method} {self.target.partition('?')[0]})"


@dataclass(frozen=True, slots=True)
class Catalogue:
    cases: tuple[Case, ...]
    divergences: tuple[Divergence, ...] = ()
    headers: HeaderRules = field(default_factory=HeaderRules)
    default_headers: tuple[tuple[str, Value], ...] = ()
    default_timeout: float = DEFAULT_TIMEOUT

    def __post_init__(self) -> None:
        _check_method_headers(self.default_headers, "[defaults].headers")
        for case in self.cases:
            _check_method_headers(case.headers, f"case {case.id}.headers")

    @classmethod
    def load(cls, path: str | Path) -> Catalogue:
        return cls.parse(_read(Path(path)))

    @classmethod
    def parse(cls, data: object) -> Catalogue:
        root = _table(
            data,
            "the catalogue",
            {"version", "defaults", "headers", "case", "divergence"},
        )
        if root.get("version") != VERSION:
            raise CatalogueError(f"version must be {VERSION}")
        defaults = _table(
            root.get("defaults", {}), "[defaults]", {"headers", "timeout"}
        )
        timeout = _timeout(defaults.get("timeout", DEFAULT_TIMEOUT), "[defaults]")
        cases = _cases(root.get("case", []))
        return cls(
            cases=cases,
            divergences=_divergences(root.get("divergence", []), cases),
            headers=_header_rules(root.get("headers", {})),
            default_headers=_headers(defaults.get("headers", {}), "[defaults].headers"),
            default_timeout=timeout,
        )

    def divergence_for(self, case_id: str) -> Divergence | None:
        for entry in self.divergences:
            if entry.case == case_id:
                return entry
        return None

    def references(self) -> Iterator[EnvRef]:
        """Every ``{ env = ... }`` reference the catalogue contains."""
        for _, value in self.default_headers:
            yield from _refs(value)
        for case in self.cases:
            for _, value in (*case.headers, *case.query):
                yield from _refs(value)
            yield from _refs(case.json)
            if case.db is not None:
                for value in case.db.params:
                    yield from _refs(value)

    def secrets(self, environ: Mapping[str, str]) -> dict[str, str]:
        """The values behind every env reference; a missing one is an error."""
        found: dict[str, str] = {}
        for ref in self.references():
            value = environ.get(ref.name, "")
            if not value:
                raise CatalogueError(
                    f"environment variable {ref.name} is not set or is empty"
                )
            found[ref.name] = value
        return found


def _read(path: Path) -> object:
    suffix = path.suffix.lower()
    if suffix not in {".toml", ".json"}:
        raise CatalogueError("a catalogue is a TOML or JSON file (YAML is not read)")
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise CatalogueError(f"the catalogue is larger than {MAX_FILE_BYTES} bytes")
        raw = path.read_bytes()
    except OSError as error:
        raise CatalogueError(f"cannot read {path.name}: {error.strerror}") from error
    try:
        if suffix == ".toml":
            return tomllib.loads(raw.decode("utf-8"))
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
        )
    except (ValueError, RecursionError) as error:
        if isinstance(error, CatalogueError):
            raise
        raise CatalogueError(
            f"{path.name} is not valid {suffix[1:].upper()}: {error}"
        ) from error


def _no_duplicates(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise CatalogueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _refuse_constant(token: str) -> Any:
    raise CatalogueError(f"{token} is not valid JSON")


def _table(
    value: object, where: str, allowed: set[str], required: tuple[str, ...] = ()
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CatalogueError(f"{where} must be a table")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise CatalogueError(f"{where}: unknown key {unknown[0]!r}")
    for key in required:
        if key not in value:
            raise CatalogueError(f"{where}: {key} is required")
    return value


def _text(value: object, where: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty):
        raise CatalogueError(f"{where} must be a non-empty string")
    if _CONTROL.search(value):
        raise CatalogueError(f"{where} must not contain control characters")
    return value


def _flag(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise CatalogueError(f"{where} must be true or false")
    return value


def _timeout(value: object, where: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not MIN_TIMEOUT <= value <= MAX_TIMEOUT
    ):
        raise CatalogueError(
            f"{where}: timeout must be {MIN_TIMEOUT}-{MAX_TIMEOUT} seconds"
        )
    return value


def _env_ref(raw: dict[str, Any], where: str) -> EnvRef:
    table = _table(raw, where, {"env", "prefix"}, ("env",))
    name = table["env"]
    if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
        raise CatalogueError(f"{where}: env must name an environment variable")
    return EnvRef(name, _text(table.get("prefix", ""), f"{where}.prefix", empty=True))


def _is_env(raw: object) -> bool:
    return isinstance(raw, dict) and "env" in raw


def _value(raw: object, where: str) -> Value:
    if isinstance(raw, dict):
        return _env_ref(raw, f"{where} (env)")
    if isinstance(raw, str):
        return _text(raw, where, empty=True)
    if isinstance(raw, bool | int):
        return raw
    if isinstance(raw, float) and math.isfinite(raw):
        return raw
    raise CatalogueError(
        f"{where} must be a string, number, boolean or {{ env = ... }}"
    )


def _check_method_headers(headers: tuple[tuple[str, Value], ...], where: str) -> None:
    for name, _ in headers:
        if name.lower() in _METHOD_OVERRIDE_HEADERS:
            raise CatalogueError(
                f"{where}: method override header {name!r} is not allowed"
            )


def _headers(raw: object, where: str) -> tuple[tuple[str, Value], ...]:
    table = _table(raw, where, set(raw) if isinstance(raw, dict) else set())
    found: list[tuple[str, Value]] = []
    for name, item in table.items():
        if not _TOKEN.fullmatch(name):
            raise CatalogueError(f"{where}: {name!r} is not a header name")
        value = _value(item, f"{where}.{name}")
        if isinstance(value, bool | float):
            raise CatalogueError(f"{where}.{name} must be a string or {{ env = ... }}")
        if not isinstance(value, EnvRef) and redact_outbound_header(name, "x") != "x":
            raise CatalogueError(
                f'{where}: header {name} carries a secret; use {{ env = "NAME" }}, '
                "never a literal value"
            )
        if name.lower() == "host":
            _host(value, f"{where}.{name}")
        found.append((name.lower(), value))
    return tuple(found)


def _host(value: Value, where: str) -> None:
    """A literal ``host`` header is checked as the client will check it."""
    if isinstance(value, str):
        try:
            check_host(value)
        except ValueError as error:
            raise CatalogueError(f"{where}: not a valid host[:port]") from error


def _query(raw: object, where: str) -> tuple[tuple[str, Value], ...]:
    table = _table(raw, where, set(raw) if isinstance(raw, dict) else set())
    found: list[tuple[str, Value]] = []
    for key, item in table.items():
        value = _value(item, f"{where}.{key}")
        if key.lower() in DEFAULT_QUERY_KEYS and not isinstance(value, EnvRef):
            raise CatalogueError(
                f'{where}: query {key} carries a secret; use {{ env = "NAME" }}'
            )
        found.append((key, value))
    return tuple(found)


def _json_tree(value: Any, where: str) -> Any:
    """The JSON body with ``{ env = ... }`` nodes turned into references."""
    if isinstance(value, dict):
        if _is_env(value):
            return _env_ref(value, f"{where} (env)")
        return {k: _json_tree(v, f"{where}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [_json_tree(v, f"{where}[]") for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise CatalogueError(f"{where}: NaN and infinities are not JSON")
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise CatalogueError(f"{where}: {type(value).__name__} is not a JSON value")


def _paths(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise CatalogueError(f"{where} must be a list of JSON paths")
    for item in raw:
        try:
            parse_path(_text(item, where))
        except ValueError as error:
            raise CatalogueError(f"{where}: path: {error}") from error
    return tuple(raw)


def _properties(raw: object, where: str) -> tuple[tuple[str, str], ...]:
    table = _table(raw, where, set(raw) if isinstance(raw, dict) else set())
    for key, name in table.items():
        try:
            parse_path(key)
        except ValueError as error:
            raise CatalogueError(f"{where}: path: {error}") from error
        if name not in PROPERTIES:
            raise CatalogueError(f"{where}: unknown property {name!r}")
    return tuple(table.items())


def _db(raw: object, where: str) -> DbCheck:
    table = _table(raw, where, {"query", "params", "unordered"}, ("query",))
    params = table.get("params", [])
    if not isinstance(params, list):
        raise CatalogueError(f"{where}.params must be a list")
    values = tuple(_value(p, f"{where}.params") for p in params)
    query = _text(table["query"], f"{where}.query")
    try:
        guard(query, len(values))
    except SqlRefused as error:
        raise CatalogueError(f"{where}.query: {error}") from error
    return DbCheck(query, values, _flag(table.get("unordered", False), where))


CASE_KEYS = {
    "id", "source", "method", "path", "query", "headers", "json", "body", "timeout",
    "skip", "any_key_order", "unordered", "body_properties", "raw", "db",
}  # fmt: skip


def _case(raw: object, position: int) -> Case:
    where = f"case #{position}"
    table = _table(raw, where, CASE_KEYS)
    case_id = table.get("id", "")
    if not isinstance(case_id, str) or not _ID.fullmatch(case_id):
        raise CatalogueError(f"{where}: id must match {_ID.pattern}")
    where = f"case {case_id}"
    method = table.get("method")
    if method not in METHODS:
        raise CatalogueError(f"{where}: method must be one of {', '.join(METHODS)}")
    path = _path(table.get("path"), where)
    if "json" in table and "body" in table:
        raise CatalogueError(f"{where}: use json or body, not both")
    body = table.get("body")
    if (
        body is not None
        and len(_text(body, f"{where}.body", empty=True).encode()) > MAX_BODY_BYTES
    ):
        raise CatalogueError(f"{where}: body is larger than {MAX_BODY_BYTES} bytes")
    case = Case(
        id=case_id,
        method=method,
        path=path,
        source=_text(table.get("source", ""), f"{where}.source", empty=True),
        query=_query(table.get("query", {}), f"{where}.query"),
        headers=_headers(table.get("headers", {}), f"{where}.headers"),
        json=_json_tree(table["json"], f"{where}.json") if "json" in table else NO_JSON,
        body=body,
        timeout=_timeout(table["timeout"], where) if "timeout" in table else None,
        skip=_text(table["skip"], f"{where}.skip") if "skip" in table else None,
        any_key_order=_flag(
            table.get("any_key_order", False), f"{where}.any_key_order"
        ),
        unordered=_paths(table.get("unordered", []), f"{where}.unordered"),
        body_properties=_properties(
            table.get("body_properties", {}), f"{where}.body_properties"
        ),
        raw=_flag(table.get("raw", False), f"{where}.raw"),
        db=_db(table["db"], f"{where}.db") if "db" in table else None,
    )
    _check_body_size(case)
    return case


def _check_body_size(case: Case) -> None:
    if case.json is not NO_JSON:
        size = len(_encode_json(case.json, lambda _ref: "").encode())
        if size > MAX_BODY_BYTES:
            raise CatalogueError(
                f"case {case.id}: body is larger than {MAX_BODY_BYTES} bytes"
            )


def _path(value: object, where: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or value.startswith("//")
        or any(c in value for c in "?# ")
        or _CONTROL.search(value)
    ):
        raise CatalogueError(
            f"{where}: path must start with / and hold no space, ?, # or control "
            "character (use query for parameters)"
        )
    return value


def _cases(raw: object) -> tuple[Case, ...]:
    if not isinstance(raw, list):
        raise CatalogueError("case must be an array of tables")
    if len(raw) > MAX_CASES:
        raise CatalogueError(f"a catalogue holds at most {MAX_CASES} cases")
    cases = tuple(_case(item, i) for i, item in enumerate(raw, 1))
    seen: set[str] = set()
    for case in cases:
        if case.id in seen:
            raise CatalogueError(f"duplicate case id {case.id!r}")
        seen.add(case.id)
    return cases


def _divergences(raw: object, cases: tuple[Case, ...]) -> tuple[Divergence, ...]:
    if not isinstance(raw, list):
        raise CatalogueError("divergence must be an array of tables")
    known = {case.id for case in cases}
    found: list[Divergence] = []
    for position, item in enumerate(raw, 1):
        where = f"divergence #{position}"
        table = _table(
            item,
            where,
            {"case", "id", "reason", "aspects"},
            ("case", "id", "reason", "aspects"),
        )
        entry = Divergence(
            _text(table["case"], f"{where}.case"),
            _text(table["id"], f"{where}.id"),
            _text(table["reason"], f"{where}.reason"),
            _aspects(table["aspects"], where),
        )
        if entry.case not in known:
            raise CatalogueError(f"{where}: unknown case {entry.case!r}")
        if any(other.case == entry.case for other in found):
            raise CatalogueError(
                f"{where}: more than one divergence for case {entry.case!r}"
            )
        found.append(entry)
    return tuple(found)


def _aspects(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise CatalogueError(f"{where}: aspects must be a non-empty list")
    for item in raw:
        if not isinstance(item, str) or not _ASPECT.fullmatch(item):
            raise CatalogueError(f"{where}: {item!r} is not a known aspect")
    return tuple(raw)


def _header_rules(raw: object) -> HeaderRules:
    table = _table(raw, "[headers]", {"ignore", "compare", "properties"})
    if "ignore" in table and "compare" in table:
        raise CatalogueError("[headers]: use ignore or compare, not both")
    properties = _table(
        table.get("properties", {}),
        "[headers].properties",
        set(table.get("properties", {})),
    )
    for name, prop in properties.items():
        if prop not in PROPERTIES or not _TOKEN.fullmatch(name):
            raise CatalogueError(
                f"[headers].properties: {name} = {prop!r} is not valid"
            )
    ignore = frozenset(
        _names(table.get("ignore", list(DEFAULT_IGNORE)), "[headers].ignore")
    )
    compare = (
        frozenset(_names(table["compare"], "[headers].compare"))
        if "compare" in table
        else None
    )
    return HeaderRules(ignore, compare, {k.lower(): v for k, v in properties.items()})


def _names(raw: object, where: str) -> list[str]:
    if not isinstance(raw, list):
        raise CatalogueError(f"{where} must be a list of header names")
    for item in raw:
        if not isinstance(item, str) or not _TOKEN.fullmatch(item):
            raise CatalogueError(f"{where}: {item!r} is not a header name")
    return [item.lower() for item in raw]


def _refs(value: object) -> Iterator[EnvRef]:
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, EnvRef):
            yield node
        elif isinstance(node, dict):
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def resolve_value(value: Value, secrets: Mapping[str, str]) -> str:
    """A header or query value as text, with env references filled in."""
    if isinstance(value, EnvRef):
        return value.prefix + secrets[value.name]
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _encode_json(tree: Any, resolve: Any) -> str:
    def fill(node: Any) -> Any:
        if isinstance(node, EnvRef):
            return resolve(node)
        if isinstance(node, dict):
            return {k: fill(v) for k, v in node.items()}
        if isinstance(node, list):
            return [fill(v) for v in node]
        return node

    return json.dumps(
        fill(tree), separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def build_request(
    catalogue: Catalogue, case: Case, secrets: Mapping[str, str]
) -> Request:
    """The request a case describes, defaults merged, secrets resolved."""
    merged: dict[str, str] = {}
    for name, value in (*catalogue.default_headers, *case.headers):
        merged[name] = resolve_value(value, secrets)
    host = merged.pop("host", None)
    body: bytes | None = None
    if case.json is not NO_JSON:
        text = _encode_json(case.json, lambda ref: ref.prefix + secrets[ref.name])
        body = text.encode("utf-8")
        merged.setdefault("content-type", "application/json")
    elif case.body is not None:
        body = case.body.encode("utf-8")
    query = urlencode([(k, resolve_value(v, secrets)) for k, v in case.query])
    return Request(
        method=case.method,
        target=f"{case.path}?{query}" if query else case.path,
        host=host,
        headers=tuple(merged.items()),
        body=body,
        timeout=case.timeout if case.timeout is not None else catalogue.default_timeout,
    )
