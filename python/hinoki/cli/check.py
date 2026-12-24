"""``hinoki check``: run the project's rules and report diagnostics.

Builds the application registry (importing the project's module, which is
application code) and loads its ``ui.Component`` templates, without starting
lifespans or touching a database or the network. Exit codes: 0 clean, 1
violations, 2 the check could not run.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import sys
from pathlib import Path
from typing import Any

from hinoki import jsontext
from hinoki.app import Hinoki
from hinoki.cli.checkfix import TABLE_RULE, apply_plan, plan_fixes, suggest_diff
from hinoki.cli.lanesnapshot import SnapshotError, lane_changes, read_snapshot
from hinoki.cli.loaderror import format_load_error
from hinoki.cli.new import add_arguments as add_new_arguments
from hinoki.cli.reportui import check_summary, check_text, optout_labels
from hinoki.cli.themecheck import check_theme, report
from hinoki.docsui.brand import problems as docs_brand_problems
from hinoki.errors import RegistrationError
from hinoki.mail import TemplateError
from hinoki.orm.drift import unusable_columns, unused_columns
from hinoki.orm.links import check_resolved
from hinoki.project import find_manifest_or_none, load_manifest
from hinoki.rules import (
    SCHEMA_VERSION,
    Diagnostic,
    Phase,
    Project,
    RuleSet,
    Status,
    actions,
    failing,
    method,
    project_models,
    qualified,
)
from hinoki.target import load_target
from hinoki.terminal import Style
from hinoki.utils import utc_today
from hinoki.waivers import NAME, WaiverError, apply_waivers, read_waivers

USAGE_ERRORS = (
    ImportError,
    AttributeError,
    ValueError,
    TypeError,
    RegistrationError,
    TemplateError,
)
WAIVERS_HELP = (
    f"waiver file (default: Hinoki(waivers=...), else {NAME} at the project root)"
)
SECURITY_RULE = "HNK-SEC-001"
NO_RULES_WARNING = (
    "warning: no rules were run, so this check proves nothing; declare them with "
    "Hinoki(rules=RuleSet(...)) or pass --rules module:ruleset"
)


def load_object(spec: str) -> object:
    """``module:attribute`` (dotted attributes allowed)."""
    return load_target(spec)


def build_app(spec: str) -> Hinoki:
    found = load_object(spec)
    if callable(found) and not isinstance(found, Hinoki):
        found = found()
    if not isinstance(found, Hinoki):
        raise TypeError(f"{spec} is not a Hinoki or a factory returning one")
    return found


def default_packages(target: str) -> tuple[str, ...]:
    """The top-level package of the target module: what the import rules scan
    when ``--package`` is not given."""
    return (target.partition(":")[0].split(".")[0],)


def import_project_models(target: str) -> None:
    """Import the models of the project that declares ``target``, so the model
    rules see them. Another target, or no manifest, imports nothing; an app
    without models (only events or components, say) is skipped."""
    path = find_manifest_or_none()
    if path is None:
        return
    manifest = load_manifest(path)
    if manifest.application != target:
        return
    for app in manifest.persistent_apps():
        manifest.models(app)


def build_rules(spec: str | None, app: Hinoki) -> RuleSet:
    if spec is None:
        return app.rules or RuleSet()
    found = load_object(spec)
    if callable(found) and not isinstance(found, RuleSet):
        found = found()
    if not isinstance(found, RuleSet):
        raise TypeError(f"{spec} is not a RuleSet")
    return found


def summary(diagnostics: list[Diagnostic]) -> dict[str, int]:
    counts = {status.value: 0 for status in Status}
    for found in diagnostics:
        counts[found.status.value] += 1
    return {**counts, "failing": len(failing(diagnostics))}


def public_actions(app: Hinoki) -> list[dict[str, str]]:
    """The actions declared ``access=Public(reason)``, for the report."""
    return [
        {
            "method": method(route),
            "path": route.path,
            "handler": qualified(route),
            "reason": route.public_reason,
        }
        for route in actions(app)
        if route.public_reason
    ]


def public_text(public: list[dict[str, str]]) -> list[str]:
    if not public:
        return []
    return [
        "Public actions:",
        *(
            f"  {item['method']} {item['path']} ({item['handler']}): {item['reason']}"
            for item in public
        ),
    ]


def untransacted_actions(app: Hinoki) -> list[dict[str, str]]:
    """The actions declared ``atomic=db.NoTransaction(reason)``, for the report."""
    return [
        {
            "method": route.method,
            "path": route.path,
            "handler": qualified(route),
            "reason": route.no_transaction_reason,
        }
        for route in app.routes
        if route.no_transaction_reason
    ]


def untransacted_text(actions: list[dict[str, str]]) -> list[str]:
    if not actions:
        return []
    return [
        "Actions without a transaction:",
        *(
            f"  {item['method']} {item['path']} ({item['handler']}): {item['reason']}"
            for item in actions
        ),
    ]


def host_exempt_actions(app: Hinoki) -> list[dict[str, str]]:
    """The actions declared ``check_host=False``, for the report."""
    return [
        {"method": route.method, "path": route.path, "handler": qualified(route)}
        for route in app.routes
        if not route.check_host
    ]


def host_exempt_text(exempt: list[dict[str, str]]) -> list[str]:
    if not exempt:
        return []
    return [
        "Host-exempt actions:",
        *(f"  {item['method']} {item['path']} ({item['handler']})" for item in exempt),
    ]


def atomic_head_actions(app: Hinoki) -> list[dict[str, str]]:
    """The atomic GET actions declared ``head=True``, for the report."""
    return [
        {"method": route.method, "path": route.path, "handler": qualified(route)}
        for route in app.routes
        if route.method == "GET"
        and (route.atomic or route.no_transaction_reason is not None)
        and route.head is True
    ]


def atomic_head_text(actions: list[dict[str, str]]) -> list[str]:
    if not actions:
        return []
    return [
        "Atomic GET actions answering HEAD:",
        *(f"  {item['method']} {item['path']} ({item['handler']})" for item in actions),
    ]


# The actions a report lists on their own: ``check_host=False`` ones, those with
# ``security_headers=False`` or ``request_id=False``, the lane changes, those
# with ``atomic=db.NoTransaction(...)``, and atomic GETs with ``head=True``.
RouteNotes = tuple[
    list[dict[str, str]],
    list[dict[str, Any]],
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
]


def header_optout_actions(app: Hinoki) -> list[dict[str, Any]]:
    """The actions declared ``security_headers=False`` or ``request_id=False``."""
    return [
        {
            "method": route.method,
            "path": route.path,
            "handler": qualified(route),
            "security_headers": route.security_headers,
            "request_id": route.request_id,
        }
        for route in app.routes
        if not (route.security_headers and route.request_id)
    ]


def header_rule_note(optouts: list[dict[str, Any]], rules: RuleSet) -> str | None:
    """A pointer at ``HNK-SEC-001`` when actions turn off security headers or the
    request id and no rule of the check enforces them."""
    if not optouts or any(rule.id == SECURITY_RULE for rule in rules.rules):
        return None
    handlers = ", ".join(repr(item["handler"]) for item in optouts)
    return (
        f"note: {len(optouts)} action(s) turn off security headers or the request "
        "id and no rule enforces them; add rules.Actions.require_security_headers"
        f"(except_=[{handlers}]) ({SECURITY_RULE}) to accept these and report new ones"
    )


def header_optout_text(optouts: list[dict[str, Any]]) -> list[str]:
    if not optouts:
        return []
    return [
        "Header opt-outs:",
        *(
            f"  {item['method']} {item['path']} ({item['handler']}): "
            + ", ".join(optout_labels(item["security_headers"], item["request_id"]))
            for item in optouts
        ),
    ]


def profile_text(profile: dict[str, Any] | None) -> list[str]:
    """The "Profile" section: every effect of the app's profile, where it came
    from (``profile``, ``argument`` or ``removed``) and its value."""
    if profile is None:
        return []
    return [
        f"Profile {profile['name']}:",
        *(
            f"  {row['id']} {row['field']} ({row['level']}, {row['origin']})"
            + ("" if row["value"] is None else f": {profile_value(row['value'])}")
            for row in profile["effects"]
        ),
    ]


def profile_value(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def lane_changes_text(changes: list[dict[str, str]]) -> list[str]:
    if not changes:
        return []
    return [
        "Lane changes:",
        *(
            f"  {item['severity']}: {item['route']}: {item['message']}"
            for item in changes
        ),
    ]


def render(
    diagnostics: list[Diagnostic],
    rule_count: int,
    fmt: str,
    style: Style | None = None,
    public: list[dict[str, str]] | None = None,
    profile: dict[str, Any] | None = None,
    routes: RouteNotes | None = None,
) -> str:
    totals = summary(diagnostics)
    public = public or []
    host_exempt, header_optouts, lanes, untransacted, atomic_head = routes or (
        [],
        [],
        [],
        [],
        [],
    )
    if fmt == "json":
        report: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "rules": rule_count,
            "summary": totals,
            "diagnostics": [d.as_dict() for d in diagnostics],
            "public": public,
        }
        optional = {
            "profile": profile,
            "host_exempt": host_exempt,
            "header_optouts": header_optouts,
            "lane_changes": lanes,
            "without_transaction": untransacted,
            "atomic_get_head": atomic_head,
        }
        report.update({key: found for key, found in optional.items() if found})
        return jsontext.dumps(report, indent=2)
    extra = [
        *public_text(public),
        *untransacted_text(untransacted),
        *atomic_head_text(atomic_head),
        *host_exempt_text(host_exempt),
        *header_optout_text(header_optouts),
        *profile_text(profile),
        *lane_changes_text(lanes),
    ]
    if style is not None and style.color:
        colored = check_text(style, diagnostics, rule_count, totals)
        return "\n".join([colored, *extra])
    lines = []
    for found in diagnostics:
        lines.append(found.text())
        if found.waiver:
            lines.append(f"    waived: {found.waiver}")
    lines.append(check_summary(rule_count, totals))
    return "\n".join([*lines, *extra])


def _load_check_app(target: str) -> Hinoki | None:
    try:
        return build_app(target)
    except (*USAGE_ERRORS, SystemExit) as exc:  # factories may exit
        print(
            f"error: cannot load {target}: {format_load_error(exc)}",
            file=sys.stderr,
        )
        return None


def run_check(args: argparse.Namespace, today: datetime.date | None = None) -> int:
    if getattr(args, "theme", None):
        return check_theme(args.theme)
    return _run_app_check(args, today)


def _run_app_check(args: argparse.Namespace, today: datetime.date | None) -> int:
    app = _load_check_app(args.target)
    if app is None:
        return 2
    try:
        app.load_components()
        if not templates_checked(app):
            return 2
        import_project_models(args.target)
        check_resolved()
        rules = build_rules(args.rules, app)
        project = Project(app, tuple(args.package or default_packages(args.target)))
        project, rules = with_live(args, project, rules)
        phase = Phase(args.phase) if args.phase else None
        waivers = read_waivers(args.waivers or app.waiver_file)
        found = rules.run(project, phase, allow_effects=args.allow_effects)
        found = apply_waivers(found, waivers, today or utc_today())
        lanes = lane_report(app, args)
        brand_problems = docs_brand_problems(app)
        optouts = header_optout_actions(app)
    except (
        *USAGE_ERRORS,
        WaiverError,
        SnapshotError,
        SystemExit,
    ) as exc:  # factories may exit
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for problem in brand_problems:
        print(f"error: {problem}", file=sys.stderr)
    print(
        render(
            found,
            len(rules.rules),
            args.format,
            Style.detect(sys.stdout),
            public_actions(app),
            app.profile_report(),
            (
                host_exempt_actions(app),
                optouts,
                lanes,
                untransacted_actions(app),
                atomic_head_actions(app),
            ),
        )
    )
    for extra in unused_live_columns(project):
        print(f"note: live column {extra} is not used by the models", file=sys.stderr)
    for extra in unusable_live_columns(project):
        print(f"note: live column {extra}; it is left to the database", file=sys.stderr)
    note = header_rule_note(optouts, rules)
    if note is not None:
        print(note, file=sys.stderr)
    if not rules.rules:
        print(NO_RULES_WARNING, file=sys.stderr)
    fixed = offer_fixes(args, found)
    remaining = [
        d for d in failing(found) if d.rule_id != TABLE_RULE or d.subject not in fixed
    ]
    return 1 if remaining or brand_problems else 0


def offer_fixes(args: argparse.Namespace, diagnostics: list[Diagnostic]) -> set[str]:
    """``--suggest`` prints the mechanical fixes as a unified diff and changes
    nothing; ``--fix`` writes them. Returns the subjects actually fixed."""
    suggest, fix = getattr(args, "suggest", False), getattr(args, "fix", False)
    if not (suggest or fix):
        return set()
    plan = plan_fixes(diagnostics)
    for reason in plan.refused:
        print(f"not fixed: {reason}", file=sys.stderr)
    if suggest:
        # the diff never shares standard output with the JSON report
        out = sys.stderr if getattr(args, "format", "text") == "json" else sys.stdout
        print(suggest_diff(plan), end="", file=out)
        return set()
    written, refused = apply_plan(plan)
    for reason in refused:
        print(f"not fixed: {reason}", file=sys.stderr)
    if refused:
        return set()
    if written:
        print(f"fixed {written} violation(s)", file=sys.stderr)
    return set(plan.fixed())


def templates_checked(app: Hinoki) -> bool:
    """Compose the configured theme and every template directory; print each
    problem with its file, line, column and source line when there is one."""
    try:
        app.check_templates()
    except RegistrationError as exc:
        report(exc)
        return False
    return True


def lane_report(app: Hinoki, args: argparse.Namespace) -> list[dict[str, str]]:
    """``--lanes-against FILE``: how the lanes differ from that snapshot (warnings
    never change the exit code); nothing is read without the option."""
    if args.lanes_against is None:
        return []
    return [c.as_dict() for c in lane_changes(app, read_snapshot(args.lanes_against))]


def with_live(
    args: argparse.Namespace, project: Project, rules: RuleSet
) -> tuple[Project, RuleSet]:
    """``--live`` reads the live schema for ``HNK-DB-003`` (and ``HNK-DB-004`` when
    the rule set lists it) and enables ``HNK-DB-003`` when the rule set does not
    list it; without it nothing is opened."""
    if not getattr(args, "live", False):
        return project, rules
    # Local import: livedrift needs the migration CLI, which imports this module.
    from hinoki.cli.livedrift import read_live, with_live_rule  # noqa: PLC0415

    live = read_live(args, project)
    return dataclasses.replace(project, live=live), with_live_rule(rules)


def unused_live_columns(project: Project) -> list[str]:
    """The live columns no model uses (empty without ``--live``)."""
    if project.live is None:
        return []
    return unused_columns(project_models(project), project.live)


def unusable_live_columns(project: Project) -> list[str]:
    """The live columns no model can declare (empty without ``--live``)."""
    if project.live is None:
        return []
    return unusable_columns(project_models(project), project.live)


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    check = commands.add_parser("check", help="run the project's rules")
    check.add_argument(
        "target", nargs="?", help="module:app or module:factory (default: project app)"
    )
    check.add_argument("--rules", help="module:ruleset (default: the app's rules)")
    check.add_argument(
        "--theme",
        metavar="PATH",
        help="check only the theme directory at PATH (no project is read)",
    )
    check.add_argument("--package", action="append", help="package to scan (static)")
    check.add_argument("--phase", choices=[p.value for p in Phase])
    check.add_argument("--waivers", help=WAIVERS_HELP)
    check.add_argument("--format", choices=["text", "json"], default="text")
    fixes = check.add_mutually_exclusive_group()
    fixes.add_argument(
        "--suggest",
        action="store_true",
        help="print the mechanical fixes as a unified diff; changes nothing",
    )
    fixes.add_argument(
        "--fix",
        action="store_true",
        help="apply the mechanical fixes to the source files (see --suggest)",
    )
    check.add_argument(
        "--allow-effects",
        action="store_true",
        help="also run rules that execute code or touch files, network or databases",
    )

    check.add_argument(
        "--live",
        action="store_true",
        help="also compare the models with the live database (opens a connection)",
    )
    check.add_argument("--database", help="database URL for --live")
    check.add_argument(
        "--lanes-against",
        type=Path,
        metavar="SNAPSHOT",
        help="warn about a route that left the native lane since this snapshot "
        "(written by hinoki routes --output)",
    )

    new = commands.add_parser("new", help="create a project an AI agent can work in")
    add_new_arguments(new)
    server = commands.add_parser(
        "mcp", help="serve project context to a coding agent over MCP (stdio)"
    )
    server.add_argument(
        "target", nargs="?", help="module:app or module:factory (default: project app)"
    )
    server.add_argument("--rules", help="module:ruleset (default: the app's rules)")
    server.add_argument("--package", action="append", help="package to scan (static)")
    server.add_argument("--models", action="append", help="module that defines models")
    server.add_argument("--waivers", help=WAIVERS_HELP)
    server.add_argument(
        "--requests",
        help="file of recent requests (default ./.hinoki/requests.jsonl)",
    )
    server.add_argument(
        "--scenarios",
        choices=["off", "read", "write"],
        default="off",
        help="offer run_scenario: read = GET, HEAD, OPTIONS, QUERY, write = any method "
        "(runs real handlers: use a disposable database)",
    )
    server.add_argument(
        "--tests",
        action="store_true",
        help="offer run_tests, which runs pytest and so executes project code",
    )
