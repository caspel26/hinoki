"""The comparison of two answers: status, headers and body.

JSON is walked with strict types (``True``, ``1`` and ``1.0`` differ), object
key order is part of the answer, and duplicate keys and ``NaN`` are detected
instead of silently resolved. Every difference carries values that already went
through the redactor and are truncated.
"""

from __future__ import annotations

import base64
import json
import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hinoki.parity.redact import Redactor, short_hash

DEFAULT_IGNORE = (
    "date",
    "server",
    "x-request-id",
    "content-length",
    "connection",
    "keep-alive",
    "transfer-encoding",
)
PROPERTIES = ("present", "absent", "uuid", "uuid7", "rfc3339", "int", "nonempty")
MAX_DIFFERENCES = 100
WILDCARD = "*"
UUID_VERSION_7 = 7
_PATH_STEP = re.compile(r"\.([A-Za-z0-9_-]+)|\[(\d+|\*)\]")
_RFC3339 = re.compile(
    r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:\d\d)"
)
_EXPIRES = re.compile(r"(;\s*expires=)[^;]*", re.IGNORECASE)
_UUID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class JsonError(ValueError):
    """The body is not JSON this tool can compare."""


class _Missing:
    def __repr__(self) -> str:
        return "<absent>"


MISSING = _Missing()
type Path = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class Difference:
    """One aspect on which the two sides answered differently."""

    aspect: str
    where: str
    ref: str
    cand: str


@dataclass(frozen=True, slots=True)
class Reply:
    """One side's answer, headers in wire order with repeats kept."""

    status: int
    items: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class HeaderRules:
    ignore: frozenset[str] = frozenset(DEFAULT_IGNORE)
    compare: frozenset[str] | None = None  # allowlist mode when set
    properties: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BodyRules:
    any_key_order: bool = False
    unordered: tuple[str, ...] = ()
    properties: tuple[tuple[str, str], ...] = ()
    raw: bool = False


@dataclass(frozen=True, slots=True)
class JsonDocument:
    value: Any = field(repr=False)
    duplicates: tuple[str, ...]


def parse_path(text: str) -> tuple[str | int, ...]:
    """``$.items[0].id`` or ``$.items[*].id`` as steps; ``*`` is a wildcard."""
    if not text.startswith("$"):
        raise ValueError(f"a JSON path starts with $: {text!r}")
    steps: list[str | int] = []
    position = 1
    while position < len(text):
        found = _PATH_STEP.match(text, position)
        if found is None:
            raise ValueError(f"unsupported JSON path: {text!r}")
        name, index = found.groups()
        if name is not None:
            steps.append(name)
        else:
            steps.append(WILDCARD if index == "*" else int(index))
        position = found.end()
    return tuple(steps)


def show_path(path: Path) -> str:
    return "$" + "".join(_show_step(step) for step in path)


def _show_step(step: str | int) -> str:
    if isinstance(step, int):
        return f"[{step}]"
    dotted = f".{step}"
    return dotted if _PATH_STEP.fullmatch(dotted) else f"[{json.dumps(step)}]"


def parse_json(raw: bytes) -> JsonDocument:
    """Decode, remembering duplicate keys; ``NaN`` and infinities are refused."""
    objects: list[dict[str, Any]] = []  # kept alive so their ids stay unique
    repeated: dict[int, set[str]] = {}

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                repeated.setdefault(id(result), set()).add(key)
            result[key] = value
        objects.append(result)
        return result

    def refuse(token: str) -> Any:
        raise JsonError(f"{token} is not valid JSON")

    def real(token: str) -> float:
        number = float(token)
        if math.isinf(number):
            raise JsonError("a number is out of range")
        return number

    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=pairs,
            parse_constant=refuse,
            parse_float=real,
        )
    except JsonError:
        raise
    except (ValueError, RecursionError) as error:
        raise JsonError(str(error)) from error
    return JsonDocument(value, _repeated_paths(value, repeated))


def _repeated_paths(value: Any, repeated: dict[int, set[str]]) -> tuple[str, ...]:
    """The full paths to repeated keys in the decoded document."""
    found: list[str] = []
    stack: list[tuple[Any, Path]] = [(value, ())]
    while repeated and stack:
        node, here = stack.pop()
        if isinstance(node, dict):
            found.extend(show_path((*here, key)) for key in repeated.pop(id(node), ()))
            stack.extend((v, (*here, k)) for k, v in node.items())
        elif isinstance(node, list):
            stack.extend((v, (*here, i)) for i, v in enumerate(node))
    return tuple(sorted(found))


def check_property(name: str, value: object) -> str | None:
    """``None`` when ``value`` has the property, else why it does not."""
    if name == "present":
        return None if value is not MISSING else "absent"
    if name == "absent":
        return None if value is MISSING else "present"
    check = _CHECKS[name]
    return None if check(value) else f"not {name}"


def _is_uuid(value: object) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _is_uuid7(value: object) -> bool:
    return _is_uuid(value) and uuid.UUID(str(value)).version == UUID_VERSION_7


def _is_rfc3339(value: object) -> bool:
    if not isinstance(value, str) or _RFC3339.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value.upper())
    except ValueError:
        return False
    return True


def _is_int(value: object) -> bool:
    if isinstance(value, str):
        digits = value.strip().removeprefix("-")
        return digits.isascii() and digits.isdigit()
    return isinstance(value, int) and not isinstance(value, bool)


def _nonempty(value: object) -> bool:
    return value is not MISSING and value not in ("", None, [], {})


_CHECKS: dict[str, Callable[[Any], bool]] = {
    "uuid": _is_uuid,
    "uuid7": _is_uuid7,
    "rfc3339": _is_rfc3339,
    "int": _is_int,
    "nonempty": _nonempty,
}


def canonical(value: Any) -> str:
    """Canonical JSON text, ``true``, ``1`` and ``1.0`` stay distinct."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _tag(value: object) -> str:
    return type(value).__name__


def _matches(pattern: tuple[str | int, ...], path: Path) -> bool:
    return len(pattern) == len(path) and all(
        isinstance(have, int) if want == WILDCARD else want == have
        for want, have in zip(pattern, path, strict=True)
    )


def _select(value: Any, pattern: tuple[str | int, ...]) -> list[tuple[Path, Any]]:
    """The nodes a path pattern names; an absent final key yields ``MISSING``."""
    found: list[tuple[Path, Any]] = [((), value)]
    for step in pattern:
        following: list[tuple[Path, Any]] = []
        for path, node in found:
            following.extend(_children(path, node, step))
        found = following
    return found


def _children(path: Path, node: Any, step: str | int) -> list[tuple[Path, Any]]:
    if isinstance(node, dict) and isinstance(step, str) and step != WILDCARD:
        return [((*path, step), node.get(step, MISSING))]
    if isinstance(node, list) and step == WILDCARD:
        return [((*path, i), item) for i, item in enumerate(node)]
    if isinstance(node, list) and isinstance(step, int):
        return [((*path, step), node[step] if step < len(node) else MISSING)]
    return [((*path, step), MISSING)] if step != WILDCARD else []


def _descendant_patterns(patterns: list[Path], path: Path) -> list[Path]:
    size = len(path)
    return [
        pattern[size:]
        for pattern in patterns
        if len(pattern) >= size and _matches(pattern[:size], path)
    ]


def _without_properties(value: Any, patterns: list[Path]) -> Any:
    if () in patterns:
        return MISSING
    if patterns and isinstance(value, dict):
        return {
            key: kept
            for key, child in value.items()
            if (
                kept := _without_properties(
                    child, _descendant_patterns(patterns, (key,))
                )
            )
            is not MISSING
        }
    if patterns and isinstance(value, list):
        return [
            kept
            for index, child in enumerate(value)
            if (
                kept := _without_properties(
                    child, _descendant_patterns(patterns, (index,))
                )
            )
            is not MISSING
        ]
    return value


class _Walk:
    """One structural comparison; collects differences up to a cap."""

    def __init__(self, rules: BodyRules, redactor: Redactor, aspect: str) -> None:
        self.rules = rules
        self.redactor = redactor
        self.aspect = aspect
        self.unordered = [parse_path(p) for p in rules.unordered]
        self.excluded = [parse_path(p) for p, _ in rules.properties]
        self.found: list[Difference] = []

    def add(self, aspect: str, path: Path, ref: object, cand: object) -> None:
        if len(self.found) < MAX_DIFFERENCES:
            self.found.append(
                Difference(
                    aspect,
                    show_path(path),
                    self.redactor.shown(_render(ref)),
                    self.redactor.shown(_render(cand)),
                )
            )

    def run(self, ref: Any, cand: Any) -> list[Difference]:
        stack: list[tuple[Path, Any, Any]] = [((), ref, cand)]
        while stack:
            path, left, right = stack.pop()
            if any(_matches(p, path) for p in self.excluded):
                continue
            stack.extend(reversed(self.step(path, left, right)))
        return self.found

    def step(self, path: Path, left: Any, right: Any) -> list[tuple[Path, Any, Any]]:
        if left is MISSING or right is MISSING or _tag(left) != _tag(right):
            self.add(self.aspect, path, left, right)
            return []
        if isinstance(left, dict):
            return self.step_dict(path, left, right)
        if isinstance(left, list):
            return self.step_list(path, left, right)
        if left != right:
            self.add(self.aspect, path, left, right)
        return []

    def step_dict(
        self, path: Path, left: dict[str, Any], right: dict[str, Any]
    ) -> list[tuple[Path, Any, Any]]:
        reordered = set(left) == set(right) and list(left) != list(right)
        if reordered and not self.rules.any_key_order:
            self.add(f"{self.aspect}-key-order", path, list(left), list(right))
        keys = [*left, *(k for k in right if k not in left)]
        return [
            ((*path, key), left.get(key, MISSING), right.get(key, MISSING))
            for key in keys
        ]

    def step_list(
        self, path: Path, left: list[Any], right: list[Any]
    ) -> list[tuple[Path, Any, Any]]:
        if any(_matches(p, path) for p in self.unordered):
            self.compare_multiset(path, left, right)
            return []
        if len(left) != len(right):
            self.add(self.aspect, path, f"{len(left)} items", f"{len(right)} items")
        return [
            ((*path, i), a, b)
            for i, (a, b) in enumerate(zip(left, right, strict=False))
        ]

    def compare_multiset(self, path: Path, left: list[Any], right: list[Any]) -> None:
        patterns = _descendant_patterns(self.excluded, path)
        ours = self.multiset(left, patterns)
        theirs = self.multiset(right, patterns)
        if ours == theirs:
            return
        only_ref = sorted((ours - theirs).elements())
        only_cand = sorted((theirs - ours).elements())
        self.add(self.aspect, path, f"only here: {only_ref}", f"only here: {only_cand}")

    @staticmethod
    def multiset(items: list[Any], patterns: list[Path]) -> Counter[str]:
        if not patterns:
            return Counter(map(canonical, items))
        stripped = _without_properties(items, patterns)
        return Counter(map(canonical, stripped))


def _render(value: object) -> str:
    if value is MISSING:
        return "<absent>"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bytes):
        return f"bytes[{len(value)}] sha256:{short_hash(value.hex())}"
    return (
        canonical(value)
        if isinstance(value, dict | list | float | int | bool | None)
        else str(value)
    )


def compare_json(
    ref: Any,
    cand: Any,
    rules: BodyRules,
    redactor: Redactor,
    *,
    aspect: str = "body",
) -> list[Difference]:
    """The typed structural walk over two decoded documents."""
    walk = _Walk(rules, redactor, aspect)
    found = walk.run(ref, cand)
    for text, prop in rules.properties:
        pattern = parse_path(text)
        found.extend(_property_differences(pattern, prop, ref, cand, redactor, aspect))
    return found


def _property_differences(
    pattern: tuple[str | int, ...],
    prop: str,
    ref: Any,
    cand: Any,
    redactor: Redactor,
    aspect: str,
) -> list[Difference]:
    ours = {show_path(p): check_property(prop, v) for p, v in _select(ref, pattern)}
    theirs = {show_path(p): check_property(prop, v) for p, v in _select(cand, pattern)}
    found: list[Difference] = []
    for where in sorted(set(ours) | set(theirs)):
        left, right = ours.get(where), theirs.get(where)
        if left is not None or right is not None:
            found.append(
                Difference(
                    f"{aspect}-property",
                    where,
                    redactor.shown(left or f"ok ({prop})"),
                    redactor.shown(right or f"ok ({prop})"),
                )
            )
    return found


def _header_map(
    items: tuple[tuple[str, str], ...], rules: HeaderRules
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for name, value in items:
        lower = name.lower()
        if lower in rules.properties:
            continue
        if rules.compare is not None:
            if lower not in rules.compare:
                continue
        elif lower in rules.ignore:
            continue
        grouped.setdefault(lower, []).append(_normalise(lower, value))
    return {name: sorted(values) for name, values in grouped.items()}


def _normalise(name: str, value: str) -> str:
    """``Set-Cookie`` expiry dates are clock noise: compared as a marker."""
    return _EXPIRES.sub(r"\1<date>", value) if name == "set-cookie" else value


def _header_differences(
    ref: Reply, cand: Reply, rules: HeaderRules, redactor: Redactor
) -> list[Difference]:
    ours, theirs = _header_map(ref.items, rules), _header_map(cand.items, rules)
    raw_ours, raw_theirs = _raw_map(ref.items), _raw_map(cand.items)
    return [
        Difference(
            f"header:{name}",
            name,
            _header_text(name, raw_ours.get(name), redactor),
            _header_text(name, raw_theirs.get(name), redactor),
        )
        for name in sorted(set(ours) | set(theirs))
        if ours.get(name) != theirs.get(name)
    ]


def _raw_map(items: tuple[tuple[str, str], ...]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for name, value in items:
        grouped.setdefault(name.lower(), []).append(value)
    return grouped


def _header_text(name: str, values: list[str] | None, redactor: Redactor) -> str:
    if values is None:
        return "<absent>"
    return redactor.shown(", ".join(redactor.header(name, v) for v in sorted(values)))


def _header_property_differences(
    ref: Reply, cand: Reply, rules: HeaderRules, redactor: Redactor
) -> list[Difference]:
    found: list[Difference] = []
    ours, theirs = _raw_map(ref.items), _raw_map(cand.items)
    for name, prop in sorted(rules.properties.items()):
        left, right = (
            _header_check(prop, ours.get(name)),
            _header_check(prop, theirs.get(name)),
        )
        if left or right:
            found.append(
                Difference(
                    f"header-property:{name}",
                    name,
                    redactor.shown(left or f"ok ({prop})"),
                    redactor.shown(right or f"ok ({prop})"),
                )
            )
    return found


def _header_check(prop: str, values: list[str] | None) -> str | None:
    if values is None:
        return check_property(prop, MISSING)
    problems = [p for v in values if (p := check_property(prop, v))]
    return problems[0] if problems else None


def _is_json(items: tuple[tuple[str, str], ...]) -> bool:
    for name, value in items:
        if name.lower() == "content-type":
            media = value.split(";")[0].strip().lower()
            return media == "application/json" or media.endswith("+json")
    return False


def _bytes_text(raw: bytes, redactor: Redactor) -> str:
    try:
        return redactor.shown(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return f"bytes[{len(raw)}] sha256:{short_hash(base64.b64encode(raw).decode())}"


def _body_differences(
    ref: Reply, cand: Reply, rules: BodyRules, redactor: Redactor
) -> list[Difference]:
    if ref.body == cand.body and not rules.properties and not rules.unordered:
        return []
    if rules.raw or not (_is_json(ref.items) and _is_json(cand.items)):
        return _raw_body(ref.body, cand.body, redactor)
    return _json_body(ref.body, cand.body, rules, redactor)


def _raw_body(ref: bytes, cand: bytes, redactor: Redactor) -> list[Difference]:
    if ref == cand:
        return []
    return [
        Difference("body", "$", _bytes_text(ref, redactor), _bytes_text(cand, redactor))
    ]


def _json_body(
    ref: bytes, cand: bytes, rules: BodyRules, redactor: Redactor
) -> list[Difference]:
    documents: list[JsonDocument | str] = []
    for raw in (ref, cand):
        try:
            documents.append(parse_json(raw))
        except JsonError as error:
            documents.append(str(error))
    left, right = documents
    if isinstance(left, str) or isinstance(right, str):
        if ref == cand:
            return []
        return [
            Difference(
                "body-decode",
                "$",
                redactor.shown(left if isinstance(left, str) else "decoded"),
                redactor.shown(right if isinstance(right, str) else "decoded"),
            )
        ]
    found: list[Difference] = []
    if left.duplicates != right.duplicates:
        found.append(
            Difference(
                "body-duplicate-keys",
                "$",
                redactor.shown(", ".join(left.duplicates) or "none"),
                redactor.shown(", ".join(right.duplicates) or "none"),
            )
        )
    return found + compare_json(left.value, right.value, rules, redactor)


def compare_replies(
    ref: Reply,
    cand: Reply,
    headers: HeaderRules,
    body: BodyRules,
    redactor: Redactor,
) -> list[Difference]:
    """Every difference between two answers, status first."""
    found: list[Difference] = []
    if ref.status != cand.status:
        found.append(Difference("status", "status", str(ref.status), str(cand.status)))
    found.extend(_header_differences(ref, cand, headers, redactor))
    found.extend(_header_property_differences(ref, cand, headers, redactor))
    found.extend(_body_differences(ref, cand, body, redactor))
    return found[:MAX_DIFFERENCES]
