"""Load an OpenAPI document, enforce its limits and resolve local ``$ref``."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hinoki import jsontext

MAX_SPEC_BYTES = 16 * 1024 * 1024
MAX_DEPTH = 64
MAX_REF_CHAIN = 32
MAX_OPERATIONS = 2000
MAX_SCHEMAS = 5000
MAX_PROPERTIES = 500
MAX_ENUM = 1000
MAX_PATH_SEGMENTS = 64
SUCCESS = range(200, 300)
REDIRECT = range(300, 400)
METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace", "query")
VERSIONS = ("3.0.", "3.1.", "3.2.")
_PARAM = re.compile(r"\{[^{}]*\}")
_TOKEN = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]')


class SpecError(Exception):
    """The document cannot be imported; the message names the reason."""


@dataclass(frozen=True, slots=True)
class Resolved:
    """A node after following its ``$ref`` chain."""

    node: dict[str, Any] | None
    pointer: str | None  # the last local pointer followed, None for an inline node
    problem: str = ""  # why it could not be resolved (external, cycle, ...)


@dataclass(frozen=True, slots=True)
class Operation:
    path: str
    method: str
    node: dict[str, Any]
    parameters: tuple[dict[str, Any], ...]  # path-level first, then the operation's


@dataclass(slots=True)
class Spec:
    doc: dict[str, Any]
    sha256: str

    def pointer(self, pointer: str) -> Any:
        """The node at a local ``#/a/b`` pointer; a missing one is an error."""
        node: Any = self.doc
        for raw in pointer.removeprefix("#").split("/")[1:]:
            key = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and key in node:
                node = node[key]
            elif (
                isinstance(node, list)
                and key.isascii()
                and key.isdigit()
                and int(key) < len(node)
            ):
                node = node[int(key)]
            else:
                raise SpecError(f"$ref points at a missing node: {pointer}")
        return node

    def resolve(self, node: object) -> Resolved:
        """Follow ``$ref`` (local pointers only, never fetched) up to a node."""
        seen: list[str] = []
        pointer: str | None = None
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            ref: str = node["$ref"]
            if not ref.startswith("#/"):
                return Resolved(
                    None, pointer, f"external $ref {ref[:80]!r} is not followed"
                )
            if ref in seen or len(seen) >= MAX_REF_CHAIN:
                return Resolved(
                    None, pointer, f"$ref chain at {ref[:80]!r} loops or is too long"
                )
            seen.append(ref)
            pointer = ref
            node = self.pointer(ref)
        if not isinstance(node, dict):
            return Resolved(None, pointer, "not an object")
        return Resolved(node, pointer)

    def operations(self) -> list[Operation]:
        """Every operation sorted by (path, method); a path item may be a ``$ref``."""
        paths = self.doc.get("paths", {})
        if not isinstance(paths, dict):
            raise SpecError("paths must be an object")
        found: dict[tuple[str, str], Operation] = {}
        for path in sorted(paths):
            item = self.resolve(paths[path]).node
            if item is not None:
                self._collect(path, item, found)
        if len(found) > MAX_OPERATIONS:
            raise SpecError(f"too many operations (limit {MAX_OPERATIONS})")
        self._check_collisions(found)
        return [found[key] for key in sorted(found)]

    @staticmethod
    def _check_collisions(found: dict[tuple[str, str], Operation]) -> None:
        shapes: dict[tuple[str, str], str] = {}
        for path, method in found:
            shape = (_PARAM.sub("{}", path), method)
            if shape in shapes:
                raise SpecError(
                    f"{method.upper()} {shapes[shape]} and {method.upper()} {path} "
                    "are the same route"
                )
            shapes[shape] = path

    def _collect(
        self, path: str, item: dict[str, Any], found: dict[tuple[str, str], Operation]
    ) -> None:
        shared = item.get("parameters", [])
        for method in METHODS:
            node = item.get(method)
            if not isinstance(node, dict):
                continue
            own = node.get("parameters", [])
            joined = [*(shared if isinstance(shared, list) else [])]
            joined += own if isinstance(own, list) else []
            params = tuple(
                p for raw in joined if (p := self.resolve(raw).node) is not None
            )
            found[(path, method)] = Operation(path, method, node, params)


def check_depth(raw: bytes) -> None:
    """Refuse nesting deeper than ``MAX_DEPTH`` before any JSON decoder sees it."""
    depth = 0
    for token in _TOKEN.finditer(raw):
        char = token.group()
        if char in (b"{", b"["):
            depth += 1
            if depth > MAX_DEPTH:
                raise SpecError(f"nesting deeper than {MAX_DEPTH} levels")
        elif char in (b"}", b"]"):
            depth -= 1


def walk(node: object) -> Iterator[object]:
    """Every value of a JSON tree, iteratively (no recursion limit to hit)."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        if isinstance(current, dict):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)


def check_limits(doc: dict[str, Any]) -> None:
    for node in walk(doc):
        if not isinstance(node, dict):
            continue
        properties = node.get("properties")
        if isinstance(properties, dict) and len(properties) > MAX_PROPERTIES:
            raise SpecError(f"an object has more than {MAX_PROPERTIES} properties")
        values = node.get("enum")
        if isinstance(values, list) and len(values) > MAX_ENUM:
            raise SpecError(f"an enum has more than {MAX_ENUM} values")
    check_components(doc)
    for path in doc.get("paths", {}) if isinstance(doc.get("paths"), dict) else ():
        if len(str(path).strip("/").split("/")) > MAX_PATH_SEGMENTS:
            raise SpecError(f"a path has more than {MAX_PATH_SEGMENTS} segments")


def check_components(doc: dict[str, Any]) -> None:
    components = doc.get("components", {})
    if not isinstance(components, dict):
        raise SpecError("components must be an object")
    schemas = components.get("schemas", {})
    if not isinstance(schemas, dict):
        raise SpecError("components.schemas must be an object")
    if len(schemas) > MAX_SCHEMAS:
        raise SpecError(f"too many schemas (limit {MAX_SCHEMAS})")


def read_bytes(path: Path) -> bytes:
    if path.suffix.lower() in {".yaml", ".yml"}:
        raise SpecError("JSON only: convert the document to JSON first")
    try:
        size = path.stat().st_size
        if size > MAX_SPEC_BYTES:
            raise SpecError(f"the document is larger than {MAX_SPEC_BYTES} bytes")
        with path.open("rb") as handle:
            raw = handle.read(MAX_SPEC_BYTES + 1)
    except OSError as error:
        raise SpecError(f"cannot read {path}: {error.strerror or error}") from error
    if len(raw) > MAX_SPEC_BYTES:
        raise SpecError(f"the document is larger than {MAX_SPEC_BYTES} bytes")
    return raw


def load(path: Path) -> Spec:
    """Read, bound and parse ``path``; nothing in it is executed or fetched."""
    return parse(read_bytes(path))


def parse(raw: bytes) -> Spec:
    """Bound and parse the bytes of a document (a file or a fetched response)."""
    check_depth(raw)
    try:
        doc = jsontext.loads(raw)
    except ValueError as error:
        raise SpecError(f"not valid JSON: {error}") from error
    version = doc.get("openapi") if isinstance(doc, dict) else None
    if not isinstance(version, str) or not version.startswith(VERSIONS):
        raise SpecError("the document needs an openapi version 3.0.x, 3.1.x or 3.2.x")
    check_limits(doc)
    return Spec(doc, hashlib.sha256(raw).hexdigest())
