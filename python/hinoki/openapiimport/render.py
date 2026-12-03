"""Model -> source text. Every string goes through ``literal``, every name through
``sourcenames``; this module never builds code from raw document text."""

from __future__ import annotations

import re

from hinoki.openapiimport.model import ErrorDef, Model, ModulePlan, OpPlan
from hinoki.openapiimport.security import Provider
from hinoki.openapiimport.typeexpr import AliasDef, ClassDef
from hinoki.sourcenames import comment, literal

NOQA = "  # noqa: F401"
ARG_ORDER = ("status", "tags", "deprecated", "access", "atomic")
TYPING = ("Annotated", "Literal")
STDLIB = {
    "UUID": "from uuid import UUID",
    "date": "from datetime import date",
    "datetime": "from datetime import datetime",
}
GENERATED = (
    "__init__.py",
    "api/__init__.py",
    "schemas.py",
    "errors.py",
    "security.py",
    "routes.py",
)


def generated_header(sha: str) -> str:
    return f"# hinoki import openapi: spec sha256={sha}; do not edit, regenerated\n"


def hand_header(sha: str) -> str:
    return (
        f"# hinoki import openapi: spec sha256={sha}; edit freely, "
        "a re-run only appends missing operations\n"
    )


def block(lines: list[str]) -> str:
    return "\n".join(lines).rstrip("\n") + "\n"


def schema_imports(module: str) -> list[str]:
    """The ``hinoki`` names the schemas use; ``Schema`` comes from ``module``
    (the profile's base when ``--profile`` is given)."""
    if module == "hinoki":
        return [f"from hinoki import UNSET, Field, Schema, Unset{NOQA}"]
    return [
        f"from hinoki import UNSET, Field, Unset{NOQA}",
        f"from {module} import Schema{NOQA}",
    ]


def schemas_text(model: Model) -> str:
    body = [definition_text(d) for d in model.definitions]
    text = "\n\n\n".join(body)
    imports = [
        *(
            f"from typing import {n}{NOQA}"
            for n in TYPING
            if re.search(rf"\b{n}\b", text)
        ),
        *(line + NOQA for n, line in STDLIB.items() if re.search(rf"\b{n}\b", text)),
        *schema_imports(model.schema_module),
    ]
    head = generated_header(model.spec_sha) + "\n".join(sorted(imports)) + "\n\n\n"
    return head + (text + "\n" if text else "")


def definition_text(definition: ClassDef | AliasDef) -> str:
    if isinstance(definition, AliasDef):
        return f"{definition.py} = {definition.expr}"
    lines = [f"class {definition.py}({definition.base}):"]
    lines += [f"    # {comment(note)}" for note in definition.notes]
    lines += [f"    {f.line}" for f in definition.fields]
    if (not definition.fields and not definition.notes) or not definition.fields:
        lines.append("    pass")
    return "\n".join(lines)


def error_line(error: ErrorDef) -> str:
    call = (
        f"define({literal(error.py)}, code={literal(error.code)}, "
        f"status={error.status}, message={literal(error.message)})"
    )
    suffix = (
        "  # TODO(code): replace with the application's error code"
        if error.todo
        else ""
    )
    return f"{error.py} = {call}{suffix}"


def errors_text(model: Model, package: str) -> str:
    plan = model.errors
    lines = [generated_header(model.spec_sha).rstrip("\n")]
    names = "define, ErrorContract" if plan.contract_body else "define"
    lines.append(f"from hinoki.errors import {names}")
    if plan.contract_body:
        lines.append(f"from {package} import schemas")
    lines += ["", ""]
    lines += [f"# {comment(note)}" for note in plan.notes]
    lines += [error_line(e) for e in plan.defs]
    if plan.contract_body:
        lines += [
            "",
            "# Pass it to the application: Hinoki(error_contract=errors.contract)",
            f"contract = ErrorContract(body={plan.contract_body}, "
            f"code_field={literal(plan.code_field)})",
        ]
    return block(lines)


def provider_text(provider: Provider) -> str:
    sig = "(self, token: str)" if provider.kind == "bearer" else "(self, value: str)"
    base, method = "BaseAuth[object]", "authenticate"
    sig = "(self, credentials: Credentials)"
    extra: list[str] = []
    if provider.kind == "bearer":
        base, method, sig = "BearerAuth[object]", "resolve_token", "(self, token: str)"
    elif provider.kind == "header":
        base, method, sig = "HeaderAuth[object]", "resolve", "(self, value: str)"
        extra = [f"    header = {literal(provider.header)}", ""]
    elif provider.note:
        extra = [f"    # TODO(security): {comment(provider.note)}; fails closed", ""]
    lines = [f"class {provider.py}({base}):", *extra]
    lines += [
        f"    def {method}{sig} -> Caller[object] | None:",
        f"        raise NotImplementedError({literal(provider.py)})",
    ]
    return "\n".join(lines)


def security_text(model: Model) -> str:
    plan = model.security
    head = (
        generated_header(model.spec_sha)
        + f"from hinoki import Access{NOQA}\n"
        + "from hinoki.auth import (  # noqa: F401\n"
        + "    AnyOf,\n    BaseAuth,\n    BearerAuth,\n    Caller,\n    Credentials,\n"
        + "    HeaderAuth,\n    Permission,\n)\n"
    )
    parts: list[str] = []
    if plan.scopes:
        members = [f"    {n} = {literal(v)}" for n, v in sorted(plan.scopes.items())]
        parts.append("\n".join(["class Scope(Permission):", *members]))
    parts += [provider_text(p) for _, p in sorted(plan.providers.items())]
    policies = [f"{p.py} = {p.expr}" for _, p in sorted(plan.policies.items())]
    if policies:
        parts.append("\n\n".join(policies))
    return head + ("\n\n" + "\n\n\n".join(parts) + "\n" if parts else "")


def routes_text(model: Model, package: str) -> str:
    lines = [
        generated_header(model.spec_sha).rstrip("\n"),
        "from hinoki import Includable",
    ]
    modules = sorted(model.modules)
    lines += [f"from {package}.api.{m} import {m}" for m in modules]
    lines += ["", "", f"routes: list[Includable] = [{', '.join(modules)}]"]
    return block(lines)


def rank(param: str) -> int:
    if param.startswith("request:"):
        return 0
    if " = None" in param:
        return 4
    if param.startswith("query:"):
        return 3
    return 2 if param.startswith(("body:", "form:")) else 1


def op_text(plan: OpPlan, group: str) -> str:
    args = sorted(plan.args, key=lambda a: ARG_ORDER.index(a.split("=")[0]))
    if plan.errors:
        args.append("errors=(" + ", ".join(f"errors.{e}" for e in plan.errors) + ",)")
    notes = "; ".join(
        f"TODO(rename): path parameter {comment(o)!r} -> {comment(n)!r}"
        for o, n in sorted(plan.renames.items())
    )
    path_line = f"    {literal(plan.path_out)},"
    lines = [f"@{group}.{plan.method}(", path_line + (f"  # {notes}" if notes else "")]
    lines.append(f"    operation_id={literal(plan.operation_id)},")
    lines += [f"    {a}," for a in args]
    params = ", ".join(sorted(plan.params, key=rank))
    lines += [
        ")",
        f"async def {plan.func}({params}) -> {plan.ret}:",
    ]
    if plan.doc:
        lines.append(f"    {plan.doc}")
    lines += [f"    # {comment(n)}" for n in plan.notes]
    lines.append(f"    raise NotImplementedError({literal(plan.func)})")
    if plan.skipped:
        lines = [
            f"# TODO(skipped): {comment(plan.skipped)}",
            *(f"# {line}" for line in lines),
        ]
    return "\n".join(lines)


def import_lines(needs: set[str], package: str) -> list[str]:
    names = (
        "Field, Public, RouteGroup, http"
        if "Public" in needs
        else "Field, RouteGroup, http"
    )
    lines = [
        f"from typing import Annotated, Literal{NOQA}",
        f"from hinoki import {names}{NOQA}",
        f"from {package} import errors, schemas, security{NOQA}",
    ]
    lines += [STDLIB[n] + NOQA for n in sorted(needs) if n in STDLIB]
    return lines


def api_text(module: ModulePlan, model: Model, package: str) -> str:
    needs = {n for op in module.ops for n in op.needs}
    tags = f"tags=({literal(module.tag)},)" if module.tag is not None else ""
    access = f"access={module.access}" if module.access else ""
    group = f"{module.py} = RouteGroup({', '.join(a for a in (tags, access) if a)})"
    ops = [op_text(op, module.py) for op in module.ops]
    head = hand_header(model.spec_sha) + "\n".join(import_lines(needs, package))
    return head + "\n\n" + group + "\n\n\n" + "\n\n\n".join(ops) + "\n"


def appended_text(
    module: ModulePlan, ops: list[OpPlan], sha: str, imported: set[str]
) -> str:
    """Stubs added to an existing hand-owned file, with any import it lacks."""
    needs = {n for op in ops for n in op.needs}
    lines = [f"# --- added by hinoki import openapi (spec sha256 {sha}) ---"]
    lines += [STDLIB[n] for n in sorted(needs) if n in STDLIB and n not in imported]
    if "Public" in needs and "Public" not in imported:
        lines.append("from hinoki import Public")
    body = [op_text(op, module.py) for op in ops]
    return "\n\n\n" + "\n".join(lines) + "\n\n\n" + "\n\n\n".join(body) + "\n"


def generated_files(model: Model, package: str) -> dict[str, str]:
    return {
        "__init__.py": "",
        "api/__init__.py": "",
        "schemas.py": schemas_text(model),
        "errors.py": errors_text(model, package),
        "security.py": security_text(model),
        "routes.py": routes_text(model, package),
    }


def module_files(model: Model, package: str) -> dict[str, str]:
    return {
        f"api/{m.py}.py": api_text(m, model, package) for m in model.modules.values()
    }
