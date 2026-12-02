"""``--verify``: import the generated package in an isolated interpreter, build the
application, run the architecture rules and compare the regenerated OpenAPI
document with the input.

The generated code only ever runs in a ``python -I`` subprocess, never in the
CLI process that read the (untrusted) document.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.openapiimport.spec import METHODS, SUCCESS, Spec

TIMEOUT_SECONDS = 120
ALLOWED_RULES = frozenset({"HNK-ACC-001", "HNK-API-003", "HNK-SCH-002"})
ALLOWED_EXTRA_STATUSES = frozenset({401, 403, 422, 429})
PARAM = re.compile(r"\{[^{}]*\}")
SCRIPT = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
package = sys.argv[2]
routes = importlib.import_module(package + ".routes").routes
contract = getattr(importlib.import_module(package + ".errors"), "contract", None)
from hinoki import Hinoki
from hinoki.rules import (
    Project, RequireAccess, RequireAtomic, RequirePagination,
    RequireStringLimits, RuleSet,
)
app = Hinoki(include=routes, enforce_rules=False, error_contract=contract)
rules = RuleSet(
    RequireAccess(), RequireAtomic(), RequirePagination(), RequireStringLimits()
)
found = rules.run(Project(app, (package,)))
print(json.dumps({"openapi": app.openapi(),
                  "diagnostics": [d.as_dict() for d in found]}))
"""


def run_isolated(root: Path, package: str) -> tuple[dict[str, Any] | None, str]:
    """The regenerated document and rule diagnostics, or why they are missing."""
    keys = ("PATH", "LANG", "SYSTEMROOT") if os.name == "nt" else ("PATH", "LANG")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    with tempfile.TemporaryDirectory() as scratch:
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, isolated interpreter
                [sys.executable, "-I", "-c", SCRIPT, str(root), package],
                cwd=scratch,
                env=env,
                capture_output=True,
                timeout=TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, f"the generated package took longer than {TIMEOUT_SECONDS}s"
    if done.returncode != 0:
        tail = done.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        return None, "the generated package does not load: " + " | ".join(tail)
    try:
        return jsontext.loads(done.stdout), ""
    except ValueError as error:
        return None, f"the verification output is not JSON: {error}"


def operations_of(
    doc: dict[str, Any], spec: Spec | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    paths = doc.get("paths", {})
    for path, item in paths.items() if isinstance(paths, dict) else ():
        resolved = spec.resolve(item).node if spec else item
        for method in METHODS:
            node = (resolved or {}).get(method)
            if isinstance(node, dict):
                found[(method, PARAM.sub("{}", path))] = {
                    "path": path, "node": node, "item": resolved,
                }  # fmt: skip
    return found


def params_of(entry: dict[str, Any], where: str, spec: Spec | None) -> list[str]:
    raw: list[object] = []
    for location in ("item", "node"):
        parameters = entry[location].get("parameters")
        if isinstance(parameters, list):
            raw.extend(parameters)
    names = []
    for item in raw:
        node = spec.resolve(item).node if spec else item
        if isinstance(node, dict) and node.get("in") == where:
            names.append(str(node.get("name")))
    return names


def statuses_of(node: dict[str, Any]) -> set[int]:
    responses = node.get("responses")
    if not isinstance(responses, dict):
        return set()
    return {int(c) for c in responses if re.fullmatch(r"[1-5]\d\d", str(c))}


def media_of(node: dict[str, Any], spec: Spec | None) -> set[str]:
    body = node.get("requestBody")
    found = (spec.resolve(body).node if spec else body) or {}
    content = found.get("content")
    if not isinstance(content, dict):
        return set()
    return {str(m).split(";")[0].strip().lower() for m in content}


def compare(
    spec: Spec, regenerated: dict[str, Any], manifest: dict[str, Any]
) -> list[str]:
    """Differences between the input and the regenerated document, per the
    subset rule of the design; an empty list means they agree."""
    planned: dict[str, Any] = manifest["operations"]
    skipped = {key for key, op in planned.items() if op["skipped"]}
    before = operations_of(spec.doc, spec)
    after = operations_of(regenerated)
    keep = {
        k: v for k, v in before.items() if f"{k[0].upper()} {v['path']}" not in skipped
    }
    problems: list[str] = []
    for key in sorted(set(keep) ^ set(after)):
        side = "missing from the regenerated document" if key in keep else "unexpected"
        problems.append(f"operation {key[0].upper()} {key[1]} is {side}")
    for key in sorted(set(keep) & set(after)):
        label = f"{key[0].upper()} {keep[key]['path']}"
        problems += compare_one(label, keep[key], after[key], planned[label], spec)
    return problems


def compare_one(
    label: str,
    old: dict[str, Any],
    new: dict[str, Any],
    plan: dict[str, Any],
    spec: Spec,
) -> list[str]:
    problems: list[str] = []
    expected_id = plan["operation_id"]
    if new["node"].get("operationId") != expected_id:
        got = new["node"].get("operationId")
        problems.append(f"{label}: operationId is {got!r}, expected {expected_id!r}")
    renames: dict[str, str] = plan["renames"]
    want_path = [renames.get(n, n) for n in params_of(old, "path", spec)]
    if want_path != params_of(new, "path", None):
        got_path = params_of(new, "path", None)
        problems.append(f"{label}: path parameters {got_path} differ from {want_path}")
    if sorted(params_of(old, "query", spec)) != sorted(params_of(new, "query", None)):
        problems.append(f"{label}: query parameters differ")
    unbound = {
        f"{w}:{n}" for w in ("header", "cookie") for n in params_of(old, w, spec)
    }
    if unbound != set(plan["not_bound"]):
        problems.append(
            f"{label}: header and cookie parameters differ from the manifest"
        )
    if plan["media"] and media_of(old["node"], spec) != media_of(new["node"], None):
        problems.append(f"{label}: request body media types differ")
    return problems + compare_statuses(label, old, new, plan)


def compare_statuses(
    label: str, old: dict[str, Any], new: dict[str, Any], plan: dict[str, Any]
) -> list[str]:
    declared = statuses_of(old["node"]) - set(plan["excluded_statuses"])
    got = statuses_of(new["node"])
    allowed = set(ALLOWED_EXTRA_STATUSES)
    if not any(c in SUCCESS for c in declared):
        allowed |= {200}
    problems = []
    if declared - got:
        problems.append(f"{label}: statuses {sorted(declared - got)} are missing")
    if got - declared - allowed:
        extra = sorted(got - declared - allowed)
        problems.append(f"{label}: statuses {extra} are not in the document")
    return problems


def verify(
    spec: Spec, output: Path, package: str, manifest: dict[str, Any]
) -> list[str]:
    depth = len(package.split("."))
    if (
        output.name != package.rsplit(".", maxsplit=1)[-1]
        or len(output.parents) < depth
    ):
        return [f"the package {package!r} does not match the directory {output}"]
    root = output.resolve().parents[depth - 1]
    result, why = run_isolated(root, package)
    if result is None:
        return [why]
    problems = [
        f"rule {d['rule']}: {d['message']}"
        for d in result["diagnostics"]
        if d["status"] in ("violated", "unverifiable")
        and d["rule"] not in ALLOWED_RULES
    ]
    return problems + compare(spec, result["openapi"], manifest)
