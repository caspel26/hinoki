"""``hinoki check --suggest`` and ``--fix``: mechanical fixes for rule violations.

Only a fix that cannot change behaviour and is the single correct edit is
offered: ``HNK-DB-001`` pins the model's current derived table name with a
``table=`` class keyword, so the physical table keeps its name. Every other rule
asks for a decision (a policy, a transaction, a return type, an index that needs
a migration) and is left to the author. Waivers are never edited. An edit is
refused when the class is not found exactly once, its header is not a plain
call, or the file changed since the rules ran.
"""

from __future__ import annotations

import ast
import dataclasses
import difflib
import hashlib
import inspect
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

from hinoki.orm import Model
from hinoki.rules import Diagnostic, Status

TABLE_RULE = "HNK-DB-001"
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LINE_END = re.compile(r"\r\n|\r|\n")


@dataclasses.dataclass(frozen=True, slots=True)
class Edit:
    """Insert ``text`` at character ``offset`` of ``path``."""

    rule: str
    subject: str
    path: Path
    offset: int
    text: str
    digest: str


@dataclasses.dataclass(frozen=True, slots=True)
class Plan:
    edits: tuple[Edit, ...] = ()
    refused: tuple[str, ...] = ()

    def fixed(self) -> frozenset[str]:
        return frozenset(edit.subject for edit in self.edits)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve_model(subject: str) -> type[Model] | None:
    """The class a ``module.Qualname`` subject names; its module is imported."""
    parts = subject.split(".")
    for cut in range(len(parts) - 1, 0, -1):
        found: object = sys.modules.get(".".join(parts[:cut]))
        for attribute in parts[cut:]:
            found = getattr(found, attribute, None)
        if inspect.isclass(found) and issubclass(found, Model):
            return found
    return None


def classes_named(tree: ast.Module, qualname: str) -> list[ast.ClassDef]:
    """The classes at ``qualname``, nested only through other classes."""
    found: list[ast.ClassDef] = []

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                name = f"{prefix}{node.name}"
                if name == qualname:
                    found.append(node)
                walk(node.body, f"{name}.")

    walk(tree.body, "")
    return found


def line_starts(source: str) -> list[int]:
    return [0, *(match.end() for match in LINE_END.finditer(source))]


def insertion_offset(source: str, node: ast.ClassDef) -> int | None:
    """Where ``, table=...`` goes: right after the last base or keyword of a
    class header with arguments none of which are starred or ``table``."""
    arguments: list[ast.expr | ast.keyword] = [*node.bases, *node.keywords]
    if not arguments:
        return None
    for item in arguments:
        if isinstance(item, ast.Starred) or (
            isinstance(item, ast.keyword) and item.arg in (None, "table")
        ):
            return None
    last = max(arguments, key=lambda a: (a.end_lineno or 0, a.end_col_offset or 0))
    if last.end_lineno is None or last.end_col_offset is None:
        return None
    starts = line_starts(source)
    line = source[starts[last.end_lineno - 1] :]
    prefix = line.encode()[: last.end_col_offset]  # ast columns count bytes
    return starts[last.end_lineno - 1] + len(prefix.decode())


class Refused(Exception):
    """The fix is not provably safe; the message says why."""


def source_of(subject: str) -> tuple[type[Model], Path]:
    model = resolve_model(subject)
    name = inspect.getsourcefile(model) if model else None
    if model is None or not name or not Path(name).is_file():
        raise Refused("the class source is not available")
    if "<locals>" in model.__qualname__ or not NAME.fullmatch(model.__table__):
        raise Refused("the class or table name is not a plain name")
    return model, Path(name)


def table_edit(found: Diagnostic) -> Edit:
    """The edit for one ``HNK-DB-001`` diagnostic; ``Refused`` when not safe."""
    model, path = source_of(found.subject)
    data = path.read_bytes()
    try:
        source = data.decode()
        tree = ast.parse(source)
    except (UnicodeDecodeError, SyntaxError):
        raise Refused(f"{path} cannot be parsed") from None
    nodes = classes_named(tree, model.__qualname__)
    offset = insertion_offset(source, nodes[0]) if len(nodes) == 1 else None
    if offset is None:
        raise Refused("the class header is ambiguous; add table= by hand")
    if not line_matches(found.location, nodes[0]):
        raise Refused(f"{path} changed since the rules ran")
    text = f', table="{model.__table__}"'
    return Edit(found.rule_id, found.subject, path, offset, text, digest(data))


def line_matches(location: str, node: ast.ClassDef) -> bool:
    """The diagnostic's ``file:line`` is the class or its first decorator."""
    _, _, line = location.rpartition(":")
    first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
    return line.isdigit() and int(line) in {node.lineno, first}


def plan_fixes(diagnostics: list[Diagnostic]) -> Plan:
    edits: dict[str, Edit] = {}
    refused: list[str] = []
    for found in diagnostics:
        if found.rule_id != TABLE_RULE or found.status is not Status.VIOLATED:
            continue
        try:
            edits.setdefault(found.subject, table_edit(found))
        except Refused as why:
            refused.append(f"{found.subject}: {why}")
    return Plan(tuple(edits.values()), tuple(refused))


def by_file(plan: Plan) -> dict[Path, list[Edit]]:
    grouped: dict[Path, list[Edit]] = defaultdict(list)
    for edit in plan.edits:
        grouped[edit.path].append(edit)
    return grouped


def edited(source: str, edits: list[Edit]) -> str:
    for edit in sorted(edits, key=lambda e: e.offset, reverse=True):
        source = source[: edit.offset] + edit.text + source[edit.offset :]
    return source


def display(path: Path) -> str:
    try:
        return os.path.relpath(path).replace(os.sep, "/")
    except ValueError:  # another drive on Windows
        return path.as_posix()


def suggest_diff(plan: Plan) -> str:
    """The plan as one unified diff (empty when there is nothing to change)."""
    parts: list[str] = []
    for path, edits in sorted(by_file(plan).items()):
        before = path.read_bytes().decode()
        after = edited(before, edits)
        name = display(path)
        parts.extend(
            difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                f"a/{name}",
                f"b/{name}",
            )
        )
    return "".join(parts)


def apply_plan(plan: Plan) -> tuple[int, list[str]]:
    """Write every file whose bytes still match what the plan was made from;
    return the number of edits written and why any file was refused."""
    written = 0
    refused: list[str] = []
    for path, edits in by_file(plan).items():
        data = path.read_bytes()
        if any(edit.digest != digest(data) for edit in edits):
            refused.append(f"{display(path)} changed since the rules ran; not edited")
            continue
        path.write_bytes(edited(data.decode(), edits).encode())
        written += len(edits)
    return written, refused
