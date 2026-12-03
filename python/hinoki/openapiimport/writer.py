"""Plan and apply the files of an import: never overwrite what a person edited.

Generator-owned files are rewritten only while they still match the hash the
manifest recorded; otherwise the new text goes to ``<file>.new``. Hand-owned
``api/<module>.py`` files are created once and later only get stubs appended for
operations they do not mention yet; they are parsed with ``ast`` and never
imported.
"""

from __future__ import annotations

import ast
import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.openapiimport.model import Model, OpPlan, build
from hinoki.openapiimport.names import NameBook, recorded_names
from hinoki.openapiimport.render import (
    appended_text,
    generated_files,
    module_files,
)
from hinoki.openapiimport.spec import MAX_SPEC_BYTES, Spec, SpecError

MANIFEST = "hinoki-import.json"
MANIFEST_VERSION = 1


@dataclass(slots=True)
class Plan:
    writes: dict[str, str] = field(default_factory=dict)  # path -> whole text
    appends: dict[str, str] = field(default_factory=dict)  # path -> text to append
    conflicts: list[str] = field(default_factory=list)
    unparseable: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.writes or self.appends or self.conflicts)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def read_text(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return "� unreadable"  # differs from any generated text


def check_output(output: Path) -> None:
    """The output directory is new, empty or holds a previous import; and no
    symlink is anywhere under it."""
    if output.is_symlink():
        raise SpecError(f"{output} is a symlink; refusing to write through it")
    if output.exists() and not output.is_dir():
        raise SpecError(f"{output} is not a directory")
    if not output.exists():
        return
    for root, dirs, files in os.walk(output, followlinks=False):
        for name in (*dirs, *files):
            if (Path(root) / name).is_symlink():
                raise SpecError(f"{Path(root) / name} is a symlink; refusing to write")
    if any(output.iterdir()) and not (output / MANIFEST).is_file():
        raise SpecError(f"{output} is not empty and has no {MANIFEST}")


def read_manifest(output: Path) -> dict[str, Any]:
    path = output / MANIFEST
    if not path.is_file():
        return {}
    try:
        if path.stat().st_size > MAX_SPEC_BYTES:
            raise ValueError("too large")
        data = jsontext.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION:
            raise ValueError("not a version 1 manifest")
        recorded_names(data.get("names", {}))
        files = data.get("files", {})
        if not isinstance(files, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in files.items()
        ):
            raise ValueError("files must map paths to hashes")
    except (OSError, ValueError) as error:
        raise SpecError(f"{path} is not a usable manifest: {error}") from error
    return data


def python_names(text: str) -> tuple[set[str], set[str], set[str]] | None:
    """``(operation_id constants, function names, imported names)`` of a module,
    read with ``ast`` only; ``None`` when it does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    ids: set[str] = set()
    funcs: set[str] = set()
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            funcs.add(node.name)
        elif isinstance(node, ast.keyword) and node.arg == "operation_id":
            if isinstance(node.value, ast.Constant) and isinstance(
                node.value.value, str
            ):
                ids.add(node.value.value)
        elif isinstance(node, ast.ImportFrom | ast.Import):
            imported.update((a.asname or a.name).split(".")[0] for a in node.names)
    return ids, funcs, imported


def missing_ops(
    ops: list[OpPlan], found: tuple[set[str], set[str], set[str]]
) -> list[OpPlan]:
    ids, funcs, _ = found
    return [
        op
        for op in ops
        if not op.skipped and op.operation_id not in ids and op.func not in funcs
    ]


def plan_files(
    output: Path, model: Model, package: str, previous: dict[str, Any]
) -> tuple[Plan, dict[str, str]]:
    """What to write, and the hashes the new manifest records."""
    plan = Plan()
    recorded: dict[str, str] = previous.get("files", {})
    hashes: dict[str, str] = {}
    for rel, text in generated_files(model, package).items():
        current = read_text(output / rel)
        if current is None or sha(current) == recorded.get(rel):
            if current != text:
                plan.writes[rel] = text
            hashes[rel] = sha(text)
        elif current == text:
            hashes[rel] = sha(text)
        else:
            plan.conflicts.append(rel)
            plan.writes[rel + ".new"] = text
            hashes[rel] = recorded.get(rel, sha(current))
    plan_modules(output, model, package, plan)
    old_ops = set(previous.get("operations", {}))
    plan.removed = sorted(old_ops - {op.key for op in model.ops})
    return plan, hashes


def plan_modules(output: Path, model: Model, package: str, plan: Plan) -> None:
    created = module_files(model, package)
    for module in model.modules.values():
        rel = f"api/{module.py}.py"
        current = read_text(output / rel)
        if current is None:
            plan.writes[rel] = created[rel]
            continue
        found = python_names(current)
        if found is None:
            plan.unparseable.append(rel)
            continue
        missing = missing_ops(module.ops, found)
        if missing:
            tail = appended_text(module, missing, model.spec_sha, found[2])
            plan.appends[rel] = tail


def manifest_text(model: Model, package: str, hashes: dict[str, str]) -> str:
    operations = {
        op.key: {
            "excluded_statuses": op.excluded,
            "function": op.func,
            "media": op.media,
            "module": op.module,
            "not_bound": op.not_bound,
            "operation_id": op.operation_id,
            "path": op.path_out,
            "renames": op.renames,
            "skipped": op.skipped,
            "statuses": op.statuses,
        }
        for op in model.ops
    }
    data = {
        "files": hashes,
        "generator": "hinoki import openapi",
        "names": model.names.used(),
        "operations": operations,
        "package": package,
        "spec_sha256": model.spec_sha,
        "todos": model.todos,
        "version": MANIFEST_VERSION,
    }
    return jsontext.dumps(data, indent=2, sort_keys=True) + "\n"


@dataclass(slots=True)
class Outcome:
    status: int
    lines: list[str]


def prepare(
    spec: Spec, output: Path, package: str, schema_module: str = "hinoki"
) -> tuple[Model, Plan, str]:
    check_output(output)
    previous = read_manifest(output)
    names = NameBook(recorded_names(previous.get("names", {})))
    model = build(spec, names, package)
    model.schema_module = schema_module
    plan, hashes = plan_files(output, model, package, previous)
    text = manifest_text(model, package, hashes)
    if read_text(output / MANIFEST) != text:
        plan.writes[MANIFEST] = text
    return model, plan, text


def describe(plan: Plan, verb: str) -> list[str]:
    lines = [f"{verb} {rel}" for rel in sorted(plan.writes) if not rel.endswith(".new")]
    lines += [f"{verb} (append) {rel}" for rel in sorted(plan.appends)]
    lines += [
        f"conflict: {rel} was edited; the new text is in {rel}.new"
        for rel in plan.conflicts
    ]
    lines += [
        f"unparseable: {rel} does not parse; nothing was written"
        for rel in plan.unparseable
    ]
    lines += [f"removed from the document (kept): {key}" for key in plan.removed]
    return lines


def apply(output: Path, plan: Plan) -> None:
    root = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    targets = {**plan.writes}
    for rel, tail in plan.appends.items():
        targets[rel] = (read_text(output / rel) or "") + tail
    for rel, text in sorted(targets.items()):
        path = (root / rel).resolve()
        if not path.is_relative_to(root) or (root / rel).is_symlink():
            raise SpecError(f"{rel} would leave {output}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8", "surrogatepass"))


def run(
    spec: Spec,
    output: Path,
    package: str,
    *,
    check: bool,
    schema_module: str = "hinoki",
) -> Outcome:
    _, plan, _ = prepare(spec, output, package, schema_module)
    if plan.unparseable:
        return Outcome(1, describe(Plan(unparseable=plan.unparseable), "wrote"))
    verb = "would write" if check else "wrote"
    lines = describe(plan, verb)
    if not check:
        apply(output, plan)
    status = 1 if (plan.conflicts or (check and plan.changed)) else 0
    return Outcome(status, lines)
