"""``hinoki diff-contract``: the findings, the allowlist and the report.

Two OpenAPI documents are reduced to the facts a client can observe (paths,
operations, declared status codes, content types, response headers, response
JSON shape and types) and compared; live samples add the differences the
parity runner finds. Nothing here performs I/O; every printed value passes a
:class:`~hinoki.parity.redact.Redactor`.
"""

from __future__ import annotations

import fnmatch
import re
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.core import redact_url_text
from hinoki.openapiimport.spec import Operation, Spec
from hinoki.parity.catalogue import CatalogueError
from hinoki.parity.redact import Redactor

SCHEMA_VERSION = 1
MAX_SHAPE_DEPTH = 16
MAX_SHAPE_NODES = 5000
MAX_ALLOWLIST_BYTES = 256 * 1024
EXIT_EQUAL, EXIT_DIFFERENT, EXIT_INCOMPLETE = 0, 1, 3
_ASPECT = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?::[a-z0-9-]+)?")
ABSENT = "absent"


@dataclass(frozen=True, slots=True)
class Finding:
    """One difference; ``origin`` is ``document`` or ``live``."""

    aspect: str
    operation: str
    where: str
    ref: str
    cand: str
    origin: str = "document"


@dataclass(frozen=True, slots=True)
class Allowance:
    id: str
    reason: str
    operation: str = "*"
    aspects: tuple[str, ...] = ()

    def matches(self, finding: Finding) -> bool:
        if not fnmatch.fnmatchcase(finding.operation, self.operation):
            return False
        return not self.aspects or any(
            finding.aspect == entry
            or finding.aspect.startswith((f"{entry}:", f"{entry}-"))
            for entry in self.aspects
        )


def load_allowlist(path: Path) -> tuple[Allowance, ...]:
    """Read a TOML allowlist; unknown keys and entries without a reason are errors."""
    try:
        if path.stat().st_size > MAX_ALLOWLIST_BYTES:
            raise CatalogueError(
                f"{path.name} is larger than {MAX_ALLOWLIST_BYTES} bytes"
            )
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise CatalogueError(f"cannot read {path.name}: {error.strerror}") from error
    except (ValueError, UnicodeDecodeError) as error:
        raise CatalogueError(f"{path.name} is not valid TOML: {error}") from error
    return parse_allowlist(data)


def parse_allowlist(data: dict[str, Any]) -> tuple[Allowance, ...]:
    unknown = sorted(set(data) - {"version", "divergence"})
    if unknown:
        raise CatalogueError(f"allowlist: unknown key {unknown[0]!r}")
    if data.get("version", 1) != 1:
        raise CatalogueError("allowlist: version must be 1")
    raw = data.get("divergence", [])
    if not isinstance(raw, list):
        raise CatalogueError("allowlist: divergence must be an array of tables")
    entries = tuple(_allowance(item, position) for position, item in enumerate(raw, 1))
    ids = [entry.id for entry in entries]
    for name in ids:
        if ids.count(name) > 1:
            raise CatalogueError(f"allowlist: duplicate id {name!r}")
    return entries


def _text(table: dict[str, Any], key: str, where: str, *, required: bool) -> str:
    value = table.get(key)
    if value is None and not required:
        return "*" if key == "operation" else ""
    if not isinstance(value, str) or not value.strip():
        raise CatalogueError(f"{where}: {key} must be a non-empty string")
    return value


def _aspects(table: dict[str, Any], where: str) -> tuple[str, ...]:
    raw = table.get("aspects", [])
    if not isinstance(raw, list):
        raise CatalogueError(f"{where}: aspects must be a list")
    for item in raw:
        if not isinstance(item, str) or not _ASPECT.fullmatch(item):
            raise CatalogueError(f"{where}: {item!r} is not a known aspect")
    return tuple(raw)


def _allowance(item: object, position: int) -> Allowance:
    where = f"allowlist divergence #{position}"
    if not isinstance(item, dict):
        raise CatalogueError(f"{where}: must be a table")
    unknown = sorted(set(item) - {"id", "reason", "operation", "aspects"})
    if unknown:
        raise CatalogueError(f"{where}: unknown key {unknown[0]!r}")
    return Allowance(
        _text(item, "id", where, required=True),
        _text(item, "reason", where, required=True),
        _text(item, "operation", where, required=False),
        _aspects(item, where),
    )


@dataclass(frozen=True, slots=True)
class ContractReport:
    ref: str
    cand: str
    findings: tuple[Finding, ...]
    approved: tuple[tuple[Finding, Allowance], ...] = ()
    unused: tuple[Allowance, ...] = ()
    incomplete: tuple[str, ...] = ()
    sampled: int = 0
    redactor: Redactor = field(default_factory=Redactor, repr=False)
    allow_unused: bool = False

    @property
    def exit_code(self) -> int:
        if self.incomplete:
            return EXIT_INCOMPLETE
        if self.findings or (self.unused and not self.allow_unused):
            return EXIT_DIFFERENT
        return EXIT_EQUAL

    def _row(self, finding: Finding, status: str) -> dict[str, str]:
        shown = self.redactor.shown
        return {
            "status": status,
            "origin": finding.origin,
            "operation": shown(finding.operation),
            "aspect": finding.aspect,
            "where": shown(finding.where),
            "ref": shown(finding.ref),
            "cand": shown(finding.cand),
        }

    def rows(self) -> list[dict[str, str]]:
        rows = [self._row(f, "different") for f in self.findings]
        for finding, allowance in self.approved:
            rows.append({**self._row(finding, "approved"), "allowlist": allowance.id})
        return rows

    def to_json(self) -> str:
        document = {
            "version": SCHEMA_VERSION,
            "ref": redact_url_text(self.ref),
            "cand": redact_url_text(self.cand),
            "totals": {
                "different": len(self.findings),
                "approved": len(self.approved),
                "unused_allowlist": len(self.unused),
                "incomplete": len(self.incomplete),
                "sampled": self.sampled,
            },
            "differences": self.rows(),
            "unused_allowlist": [
                {"id": entry.id, "reason": entry.reason} for entry in self.unused
            ],
            "incomplete": [self.redactor.shown(item) for item in self.incomplete],
        }
        return jsontext.dumps(document, indent=2) + "\n"

    def table(self) -> str:
        columns = ("status", "origin", "operation", "aspect", "where", "ref", "cand")
        rows = [
            [
                row.get(name, "")
                + (
                    f" ({row['allowlist']})"
                    if name == "status" and "allowlist" in row
                    else ""
                )
                for name in columns
            ]
            for row in self.rows()
        ]
        lines = _grid([[name.upper() for name in columns], *rows]) if rows else []
        lines += [f"unused allowlist entry {e.id}: {e.reason}" for e in self.unused]
        lines += [f"incomplete: {self.redactor.shown(i)}" for i in self.incomplete]
        counts = (
            f"{len(self.findings)} different, {len(self.approved)} approved, "
            f"{len(self.unused)} unused allowlist entries, {self.sampled} live samples"
        )
        return "\n".join([*lines, counts]) + "\n"


def _grid(rows: list[list[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    return [
        "  ".join(
            cell.ljust(width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    ]


def apply_allowlist(
    findings: Iterable[Finding], allowlist: tuple[Allowance, ...]
) -> tuple[
    tuple[Finding, ...], tuple[tuple[Finding, Allowance], ...], tuple[Allowance, ...]
]:
    """Split findings into unapproved and approved; also the entries nothing used."""
    open_: list[Finding] = []
    approved: list[tuple[Finding, Allowance]] = []
    used: set[str] = set()
    for finding in findings:
        entry = next((a for a in allowlist if a.matches(finding)), None)
        if entry is None:
            open_.append(finding)
        else:
            approved.append((finding, entry))
            used.add(entry.id)
    unused = tuple(a for a in allowlist if a.id not in used)
    return tuple(open_), tuple(approved), unused


class _Shape:
    """The JSON shape of one schema: ``path -> type`` and the key order per object."""

    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        self.types: dict[str, str] = {}
        self.order: dict[str, list[str]] = {}
        self._stack: list[str] = []

    def walk(
        self, raw: object, path: str, depth: int, *, optional: bool = False
    ) -> None:
        if len(self.types) >= MAX_SHAPE_NODES:
            return
        resolved = self.spec.resolve(raw)
        mark = "?" if optional else ""
        if resolved.node is None:
            self.types[path] = "unresolved" + mark
            return
        pointer = resolved.pointer
        if depth > MAX_SHAPE_DEPTH or (pointer is not None and pointer in self._stack):
            self.types[path] = "recursive" + mark
            return
        if pointer is not None:
            self._stack.append(pointer)
        try:
            self._visit(self._flatten(resolved.node, 0), path, depth, mark)
        finally:
            if pointer is not None:
                self._stack.pop()

    def _visit(self, node: dict[str, Any], path: str, depth: int, mark: str) -> None:
        self.types[path] = self._describe(node) + mark
        properties = node.get("properties")
        if isinstance(properties, dict) and properties:
            self.order[path] = list(properties)
            required = node.get("required")
            names = required if isinstance(required, list) else []
            for name, sub in properties.items():
                self.walk(sub, f"{path}.{name}", depth + 1, optional=name not in names)
        if "items" in node:
            self.walk(node["items"], f"{path}[]", depth + 1)

    def _flatten(self, node: dict[str, Any], depth: int) -> dict[str, Any]:
        parts = [node, *self._members(node, depth)]
        merged: dict[str, Any] = {"properties": {}, "required": []}
        for part in parts:
            for key in ("type", "format", "nullable", "items", "anyOf", "oneOf"):
                if key in part:
                    merged.setdefault(key, part[key])
            merged["properties"].update(_mapping(part.get("properties")))
            merged["required"].extend(_sequence(part.get("required")))
        return merged

    def _members(self, node: dict[str, Any], depth: int) -> list[dict[str, Any]]:
        if depth >= MAX_SHAPE_DEPTH:
            return []
        resolved = (self.spec.resolve(raw).node for raw in _sequence(node.get("allOf")))
        return [self._flatten(member, depth + 1) for member in resolved if member]

    def _describe(self, node: dict[str, Any]) -> str:
        names = self._type_names(node, 0)
        text = "|".join(sorted(names)) or "any"
        fmt = node.get("format")
        if isinstance(fmt, str) and len(names) == 1:
            text += f"({fmt})"
        return text

    def _type_names(self, node: dict[str, Any], depth: int) -> set[str]:
        declared = node.get("type")
        names = {str(n) for n in declared} if isinstance(declared, list) else set()
        if isinstance(declared, str):
            names.add(declared)
        if not names and node.get("properties"):
            names.add("object")
        if not names and "items" in node:
            names.add("array")
        if node.get("nullable") is True:
            names.add("null")
        for key in ("anyOf", "oneOf"):
            for raw in _sequence(node.get(key)):
                names |= self._branch_names(raw, depth)
        return names

    def _branch_names(self, raw: object, depth: int) -> set[str]:
        resolved = self.spec.resolve(raw)
        pointer = resolved.pointer
        if resolved.node is None or depth >= MAX_SHAPE_DEPTH or pointer in self._stack:
            return {"any"}  # unresolved, too deep or a cycle through a union
        if pointer is not None:
            self._stack.append(pointer)
        try:
            return self._type_names(self._flatten(resolved.node, depth), depth + 1)
        finally:
            if pointer is not None:
                self._stack.pop()


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sequence(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


@dataclass(frozen=True, slots=True)
class _Response:
    headers: dict[str, str]
    content_types: str
    types: dict[str, str]
    order: dict[str, list[str]]


def _headers(spec: Spec, node: dict[str, Any]) -> dict[str, str]:
    raw = node.get("headers")
    found: dict[str, str] = {}
    for name, item in (raw if isinstance(raw, dict) else {}).items():
        if str(name).lower() == "content-type":
            continue
        header = spec.resolve(item).node or {}
        shape = _Shape(spec)
        shape.walk(
            header.get("schema"), "$", 0, optional=header.get("required") is not True
        )
        found[str(name).lower()] = shape.types.get("$", "any")
    return found


def _response(spec: Spec, raw: object) -> _Response:
    node = spec.resolve(raw).node or {}
    content = node.get("content")
    media = content if isinstance(content, dict) else {}
    shape = _Shape(spec)
    for name in sorted(media):
        entry = spec.resolve(media[name]).node or {}
        if "json" in str(name).lower() and "schema" in entry:
            shape.walk(entry["schema"], "$", 0)
            break
    return _Response(
        _headers(spec, node),
        ", ".join(sorted(str(n).lower() for n in media)),
        shape.types,
        shape.order,
    )


def _responses(spec: Spec, operation: Operation) -> dict[str, _Response]:
    raw = operation.node.get("responses")
    return {
        str(status): _response(spec, item)
        for status, item in (raw if isinstance(raw, dict) else {}).items()
    }


def _compare_maps(
    key: str,
    aspect: Callable[[str], str],
    where: Callable[[str], str],
    ref: dict[str, str],
    cand: dict[str, str],
) -> list[Finding]:
    return [
        Finding(
            aspect(name),
            key,
            where(name),
            ref.get(name, ABSENT),
            cand.get(name, ABSENT),
        )
        for name in sorted(ref.keys() | cand.keys())
        if ref.get(name) != cand.get(name)
    ]


def _response_findings(
    key: str, status: str, ref: _Response, cand: _Response, *, key_order: bool
) -> list[Finding]:
    found = _compare_maps(
        key,
        lambda n: f"header:{n}",
        lambda n: f"{status} header {n}",
        ref.headers,
        cand.headers,
    )
    if ref.content_types != cand.content_types:
        found.append(
            Finding(
                "header:content-type",
                key,
                f"{status} content types",
                ref.content_types or ABSENT,
                cand.content_types or ABSENT,
            )
        )
    found += _compare_maps(
        key, lambda _: "body", lambda n: f"{status} {n}", ref.types, cand.types
    )
    if key_order:
        found += _order_findings(key, status, ref, cand)
    return found


def _order_findings(
    key: str, status: str, ref: _Response, cand: _Response
) -> list[Finding]:
    return [
        Finding(
            "body-key-order",
            key,
            f"{status} {path}",
            ", ".join(order),
            ", ".join(cand.order[path]),
        )
        for path, order in sorted(ref.order.items())
        if path in cand.order
        and order != cand.order[path]
        and set(order) == set(cand.order[path])
    ]


def _operation_findings(
    key: str,
    ref: Operation,
    cand: Operation,
    ref_spec: Spec,
    cand_spec: Spec,
    *,
    key_order: bool,
) -> list[Finding]:
    left, right = _responses(ref_spec, ref), _responses(cand_spec, cand)
    found: list[Finding] = []
    for status in sorted(left.keys() | right.keys()):
        if status not in left or status not in right:
            found.append(
                Finding(
                    "status",
                    key,
                    f"response {status}",
                    "declared" if status in left else ABSENT,
                    "declared" if status in right else ABSENT,
                )
            )
        else:
            found += _response_findings(
                key, status, left[status], right[status], key_order=key_order
            )
    return found


def diff_documents(ref: Spec, cand: Spec, *, key_order: bool = False) -> list[Finding]:
    """Every contract difference between two documents, in operation order."""
    left = {f"{op.method.upper()} {op.path}": op for op in ref.operations()}
    right = {f"{op.method.upper()} {op.path}": op for op in cand.operations()}
    ref_paths = {op.path for op in left.values()}
    cand_paths = {op.path for op in right.values()}
    found: list[Finding] = []
    for key in sorted(left.keys() | right.keys()):
        if key in left and key in right:
            found += _operation_findings(
                key, left[key], right[key], ref, cand, key_order=key_order
            )
            continue
        side = left.get(key) or right[key]
        known = cand_paths if key in left else ref_paths
        aspect = "operation" if side.path in known else "path"
        found.append(
            Finding(
                aspect,
                key,
                aspect,
                "declared" if key in left else ABSENT,
                "declared" if key in right else ABSENT,
            )
        )
    return found
