"""Consolidated, non-invasive project diagnostics for ``hinoki doctor``."""

from __future__ import annotations

import argparse
import importlib.metadata
import platform
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Literal

import hinoki
import hinoki.core as native_core
from hinoki import jsontext
from hinoki.admin.modeladmin import ModelAdmin
from hinoki.app import Hinoki
from hinoki.cli.actioninfo import (
    describe_action_detail,
    find_action,
    parse_action_selector,
    render_action_text,
)
from hinoki.cli.check import build_app
from hinoki.cli.lanesnapshot import decisions_of
from hinoki.cli.loaderror import describe_load_error
from hinoki.cli.reportui import doctor_text
from hinoki.orm import Model
from hinoki.project import (
    ProjectError,
    ProjectManifest,
    add_project_root,
    find_manifest_or_none,
    load_manifest,
)
from hinoki.resources import CrudBase, _CrudConfig
from hinoki.settings import Settings
from hinoki.terminal import Style

Status = Literal["ok", "warning", "failed", "skipped"]
APPLICATION_CHECKS = (
    "application.load",
    "application.routes",
    "application.settings",
    "application.openapi",
    "application.lanes",
)


@dataclass(frozen=True, slots=True)
class Check:
    id: str
    status: Status
    message: str
    remediation: str | None = None


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    command = commands.add_parser(
        "doctor", help="diagnose the local Hinoki project and environment"
    )
    command.add_argument(
        "target",
        nargs="?",
        help="module:app or module:factory (imports application Python code)",
    )
    command.add_argument(
        "--action",
        help="inspect one action's effective policy and execution lane (METHOD:/path)",
    )
    command.add_argument("--format", choices=["text", "json"], default="text")
    command.epilog = (
        "Application diagnostics import the selected Python target. Doctor does "
        "not connect to a database, write files, run rules, start a server, or "
        "call lifecycle hooks."
    )


def _check_manifest() -> tuple[Check, ProjectManifest | None]:
    path = find_manifest_or_none()
    if path is None:
        return Check("project.manifest", "skipped", "no hinoki.toml found"), None
    try:
        manifest = load_manifest(path)
    except (ProjectError, OSError, UnicodeError, ValueError) as exc:
        return (
            Check(
                "project.manifest",
                "failed",
                f"hinoki.toml is invalid ({type(exc).__name__})",
                "Correct hinoki.toml and rerun `hinoki doctor`.",
            ),
            None,
        )
    return (
        Check(
            "project.manifest",
            "ok",
            f"{len(manifest.apps)} app(s) registered",
        ),
        manifest,
    )


def _environment_checks() -> list[Check]:
    checks = [
        Check("environment.hinoki", "ok", f"Hinoki {hinoki.__version__}"),
        Check("environment.python", "ok", f"Python {platform.python_version()}"),
        Check(
            "environment.extension",
            "ok" if native_core.__file__ else "warning",
            "native extension loaded"
            if native_core.__file__
            else "native extension path is unavailable",
        ),
    ]
    try:
        importlib.metadata.version("granian")
    except importlib.metadata.PackageNotFoundError:
        checks.append(
            Check(
                "environment.server",
                "warning",
                "Granian is not installed (needed for --server granian)",
                "Install Hinoki with its granian extra to serve with Granian.",
            )
        )
    else:
        checks.append(Check("environment.server", "ok", "Granian is installed"))
    return checks


TARGET_HINT = (
    "Check the module:attribute target and inspect it with `hinoki routes TARGET`."
)
BUILD_HINT = (
    "The application could not be built; the message above gives the cause "
    "(`hinoki routes TARGET` fails with the same error)."
)


def _load_failure(exc: BaseException, limit: int = 300) -> tuple[str, str]:
    """Summary and fix of a load failure via the shared CLI load-error helper."""
    summary, has_message = describe_load_error(exc, limit=limit)
    hint = BUILD_HINT if has_message else TARGET_HINT
    return f"target could not be loaded ({summary})", hint


def _crud_scoped_models(app: Hinoki) -> set[type[Model]]:
    scoped: set[type[Model]] = set()
    for route in app.routes:
        owner = route.owner
        if isinstance(owner, type) and issubclass(owner, CrudBase):
            resource = vars(owner).get("resource")
            if isinstance(resource, _CrudConfig) and resource.row_scope is not None:
                scoped.add(resource.model)
    return scoped


def _admin_scope_check(app: Hinoki) -> Check | None:
    admins = getattr(app, "_admins", ())
    if not admins:
        return None
    scoped_models = _crud_scoped_models(app)
    if not scoped_models:
        return None
    unscoped = [
        entry.model.__name__
        for admin in admins
        for entry in getattr(admin, "models", {}).values()
        if (
            entry.model in scoped_models
            and entry.scope is None
            and type(entry).queryset is ModelAdmin.queryset
        )
    ]
    if unscoped:
        names = ", ".join(sorted(set(unscoped)))
        return Check(
            "application.admin_scope",
            "warning",
            f"RowScope model(s) in Admin lack scope or custom queryset(): {names}",
            "Set ModelAdmin.scope = ... or override ModelAdmin.queryset().",
        )
    return Check(
        "application.admin_scope",
        "ok",
        "all RowScope models in Admin are scoped",
    )


def _lane_check(app: Hinoki) -> Check:
    try:
        decisions = list(decisions_of(app).values())
    except Exception as exc:  # inspection can invoke application schema hooks
        return Check(
            "application.lanes",
            "skipped",
            f"lane inspection failed ({type(exc).__name__})",
        )
    counts = Counter(decision.mode for decision in decisions)
    native = sum(decision.lane == "native" for decision in decisions)
    static = native - counts["crud"] - counts["driven"] - counts["driven_in_task"]
    files = f", {static} static" if static else ""
    return Check(
        "application.lanes",
        "ok",
        f"{len(app.routes)} route(s): {native} native ({counts['crud']} CRUD, "
        f"{counts['driven']} driven, {counts['driven_in_task']} start in a task"
        f"{files}), {len(app.routes) - native} Python; see hinoki routes --lanes",
    )


def _skipped_app_checks(reason: str, identifiers: tuple[str, ...]) -> list[Check]:
    return [Check(identifier, "skipped", reason) for identifier in identifiers]


def _target_check(
    target: str, manifest: ProjectManifest | None
) -> tuple[list[Check], int]:
    if manifest is not None:
        add_project_root(manifest)
    try:
        app = build_app(target)
    except (Exception, SystemExit) as exc:
        summary, fix = _load_failure(exc)
        return (
            [
                Check("application.load", "failed", summary, fix),
                *_skipped_app_checks(
                    "application did not load", APPLICATION_CHECKS[1:]
                ),
            ],
            2,
        )

    checks = [Check("application.load", "ok", "application loaded")]
    checks.append(
        Check("application.routes", "ok", f"{len(app.routes)} route(s) registered")
    )
    if isinstance(app.settings, Settings):
        checks.append(Check("application.settings", "ok", "typed settings validated"))
    elif app.settings is None:
        checks.append(
            Check("application.settings", "skipped", "no settings object configured")
        )
    else:
        checks.append(
            Check(
                "application.settings",
                "warning",
                "custom settings object is not a Hinoki Settings instance",
            )
        )
    try:
        app.openapi()
    except Exception as exc:  # user-defined schema hooks can raise arbitrary errors
        checks.append(
            Check(
                "application.openapi",
                "failed",
                f"OpenAPI generation failed ({type(exc).__name__})",
                "Inspect route and Schema declarations, then run "
                "`hinoki openapi TARGET` for details.",
            )
        )
        checks.append(
            Check("application.lanes", "skipped", "OpenAPI generation failed")
        )
        return checks, 1
    checks.append(Check("application.openapi", "ok", "document generated in memory"))
    checks.append(_lane_check(app))
    admin_scope = _admin_scope_check(app)
    if admin_scope is not None:
        checks.append(admin_scope)
    return checks, 0


def collect(target: str | None) -> tuple[list[Check], int]:
    checks = _environment_checks()
    manifest_check, manifest = _check_manifest()
    checks.append(manifest_check)

    selected = target
    if selected is None and manifest is not None:
        selected = manifest.application
    if manifest_check.status == "failed" and target is None:
        checks.extend(
            _skipped_app_checks("manifest validation failed", APPLICATION_CHECKS)
        )
        return checks, 1
    if selected is None:
        checks.extend(
            _skipped_app_checks("no application target selected", APPLICATION_CHECKS)
        )
        checks.append(
            Check(
                "next_step",
                "warning",
                "pass TARGET or set project.application in hinoki.toml",
            )
        )
        return checks, 0
    app_checks, code = _target_check(selected, manifest if target is None else None)
    checks.extend(app_checks)
    return checks, max(code, int(manifest_check.status == "failed"))


NOTE = (
    "Database and migration state were not checked; use `hinoki migrations "
    "status` and `hinoki migrations plan --check` when needed."
)


def render(checks: list[Check], fmt: str, style: Style | None = None) -> str:
    if fmt == "json":
        return (
            jsontext.dumps(
                {"schema_version": 1, "checks": [asdict(check) for check in checks]},
                indent=2,
            )
            + "\n"
        )
    if style is not None and style.color:
        return doctor_text(style, checks, NOTE)
    lines = ["Hinoki doctor"]
    for check in checks:
        suffix = f" — {check.remediation}" if check.remediation else ""
        lines.append(f"{check.status:<7} {check.id:<25} {check.message}{suffix}")
    lines.append(NOTE)
    return "\n".join(lines) + "\n"


def _load_action_app(target: str | None) -> tuple[Hinoki | None, str | None]:
    manifest_check, manifest = _check_manifest()
    if manifest_check.status == "failed" and target is None:
        return None, "hinoki.toml is invalid"
    selected = (
        target if target is not None else (manifest.application if manifest else None)
    )
    if selected is None:
        return None, "pass TARGET or set project.application in hinoki.toml"
    if target is None and manifest is not None:
        add_project_root(manifest)
    try:
        return build_app(selected), None
    except (Exception, SystemExit) as exc:
        summary, _ = _load_failure(exc)
        return None, summary


def _run_action_doctor(target: str | None, selector: str, fmt: str) -> int:
    try:
        parse_action_selector(selector)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    app, error = _load_action_app(target)
    if app is None:
        print(f"error: {error}", file=sys.stderr)
        return 2
    route = find_action(app, selector)
    if route is None:
        print(f"error: no action matching {selector!r}", file=sys.stderr)
        return 1
    info = describe_action_detail(app, route)
    if fmt == "json":
        print(jsontext.dumps({"schema_version": 1, "action": info}, indent=2))
    else:
        print(render_action_text(info), end="")
    return 0


def run_doctor(args: argparse.Namespace) -> int:
    if args.action is not None:
        return _run_action_doctor(args.target, args.action, args.format)
    checks, code = collect(args.target)
    print(
        render(checks, args.format, Style.detect(sys.stdout)), end="", file=sys.stdout
    )
    return code
