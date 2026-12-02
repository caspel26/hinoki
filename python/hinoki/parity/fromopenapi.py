"""``hinoki parity init --from-openapi``: a starter catalogue of GET cases.

It reads the document with the OpenAPI importer's loader (same limits, nothing
fetched or executed) and writes one case per ``GET`` operation. A required
path, query, header or cookie parameter gets its ``example``, ``examples`` or
``default`` when that is a scalar; otherwise the case is written with a
``skip`` that names the missing value. Non-GET operations are never written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from hinoki import jsontext
from hinoki.openapiimport.spec import Operation, Spec, load
from hinoki.parity.catalogue import MAX_CASES, CatalogueError

_SLUG = re.compile(r"[^A-Za-z0-9_.:-]+")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
MAX_ID = 128
type Scalar = str | int | float | bool


def starter(spec: Spec) -> str:
    """The catalogue text for ``spec``'s GET operations."""
    operations = [op for op in spec.operations() if op.method == "get"]
    if len(operations) > MAX_CASES:
        raise CatalogueError(f"more than {MAX_CASES} GET operations")
    used: set[str] = set()
    blocks = ["version = 1\n"]
    blocks.extend(_case(spec, op, _case_id(op, used)) for op in operations)
    return "\n".join(blocks)


def write(spec_path: Path, output: Path) -> int:
    """Write the starter catalogue; an existing file is never overwritten."""
    text = starter(load(spec_path))
    try:
        with output.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError as error:
        raise CatalogueError(
            f"{output} exists; remove it or pick another path"
        ) from error
    except OSError as error:
        raise CatalogueError(f"cannot write {output}: {error.strerror}") from error
    return text.count("[[case]]")


def _case_id(operation: Operation, used: set[str]) -> str:
    named = operation.node.get("operationId")
    base = named if isinstance(named, str) and named else f"get {operation.path}"
    slug = _SLUG.sub("_", base).strip("_.:-") or "get"
    slug = slug[:MAX_ID]
    candidate, number = slug, 1
    while candidate in used:
        number += 1
        candidate = f"{slug[: MAX_ID - 6]}_{number}"
    used.add(candidate)
    return candidate


def _scalar(spec: Spec, parameter: dict[str, Any]) -> Scalar | None:
    """``example``, the first of ``examples``, or ``default`` when it is a scalar."""
    schema = spec.resolve(parameter.get("schema")).node or {}
    candidates: list[Any] = [parameter.get("example")]
    examples = parameter.get("examples")
    if isinstance(examples, dict):
        for item in examples.values():
            node = spec.resolve(item).node
            candidates.append(node.get("value") if node else None)
    candidates.append(schema.get("example"))
    schema_examples = schema.get("examples")
    if isinstance(schema_examples, list):
        candidates.extend(schema_examples)
    candidates.append(schema.get("default"))
    for value in candidates:
        if isinstance(value, str | int | float | bool):
            return value
    return None


@dataclass(slots=True)
class _Filled:
    """A case's path and query with the parameter values found, and what is missing."""

    path: str
    query: dict[str, Scalar]
    missing: list[str]

    def add(self, name: str, place: str, value: Scalar | None) -> None:
        if value is None or place in {"header", "cookie"}:
            self.missing.append(name)  # a header or cookie value is never guessed
        elif place == "path":
            token, text = "{" + name + "}", quote(_text(value), safe="")
            self.path = self.path.replace(token, text)
        else:
            self.query[name] = value


def _required(parameter: dict[str, Any]) -> tuple[str, str] | None:
    name, place = parameter.get("name"), parameter.get("in")
    if not isinstance(name, str) or place not in {"path", "query", "header", "cookie"}:
        return None
    if parameter.get("required") is True or place == "path":
        return name, place
    return None


def _case(spec: Spec, operation: Operation, case_id: str) -> str:
    filled = _Filled(operation.path, {}, [])
    for parameter in operation.parameters:
        found = _required(parameter)
        if found is not None:
            filled.add(*found, _scalar(spec, parameter))
    for name in _PLACEHOLDER.findall(filled.path):
        if name not in filled.missing:
            filled.missing.append(name)
    lines = [
        "[[case]]",
        f"id = {jsontext.toml_value(case_id)}",
        f"source = {jsontext.toml_value(f'GET {operation.path}')}",
        'method = "GET"',
        f"path = {jsontext.toml_value(filled.path)}",
    ]
    if filled.query:
        pairs = ", ".join(
            f"{jsontext.toml_value(k)} = {_literal(v)}" for k, v in filled.query.items()
        )
        lines.append(f"query = {{ {pairs} }}")
    if filled.missing:
        reason = "needs a value for " + ", ".join(filled.missing)
        lines.append(f"skip = {jsontext.toml_value(reason)}")
    return "\n".join(lines) + "\n"


def _text(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _literal(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return jsontext.toml_value(value)
    return repr(value)
