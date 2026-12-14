"""``hinoki routes``: every action of an application on one screen.

    hinoki routes                                      # the project's application
    hinoki routes notes.main:app --path /notes --method GET --format json

Lists method, path, handler and access in path order. Nothing is served and no
database is opened; the application is built the way ``hinoki check`` builds it.
An action declared ``check_host=False`` is marked ``any host``; one declared
``security_headers=False`` or ``request_id=False`` is marked ``no security
headers`` or ``no request id``.
``--lanes`` adds, for each route, whether the Rust server runs it natively and,
if not, why it uses the Python lane and what would change that.
``--output FILE`` writes a lane snapshot and ``--check FILE`` compares the
application with one (exit 1 when a route left the native lane).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hinoki import jsontext
from hinoki.access import Access
from hinoki.app import Hinoki
from hinoki.cli.check import USAGE_ERRORS, build_app
from hinoki.cli.lanesnapshot import (
    SnapshotError,
    decisions_of,
    lane_changes,
    read_snapshot,
    write_snapshot,
)
from hinoki.cli.loaderror import format_load_error
from hinoki.cli.reportui import (
    ANY_HOST,
    any_host_suffix,
    lane_suffix,
    optout_labels,
    route_row,
)
from hinoki.routing import Route
from hinoki.rules import qualified
from hinoki.runtime.binding import Binding, bind
from hinoki.runtime.laneplan import LaneDecision, explain
from hinoki.sourcenames import visible
from hinoki.terminal import Style


def add_arguments(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    sub = commands.add_parser("routes", help="list the application's routes")
    sub.add_argument(
        "target",
        nargs="?",
        help="module:app, or a factory returning the app (default: project app)",
    )
    sub.add_argument("--path", default="", help="only paths starting with this")
    sub.add_argument("--method", default="", help="only this HTTP method")
    sub.add_argument("--format", choices=["text", "json"], default="text")
    sub.add_argument(
        "--lanes",
        action="store_true",
        help="show the Rust server lane of each route, why and the fix "
        "(always present in JSON)",
    )
    snapshot = sub.add_mutually_exclusive_group()
    snapshot.add_argument(
        "--output", type=Path, help="write a lane snapshot to this file"
    )
    snapshot.add_argument(
        "--check",
        type=Path,
        help="compare the lanes with this snapshot; exit 1 when a route left "
        "the native lane",
    )


def access_of(route: Route) -> str:
    access: Access | None = route.access
    if access is None:
        return "public"
    permissions = ",".join(sorted(access.permissions))
    return (
        f"{type(access.auth).__name__}[{permissions}]"
        if permissions
        else (type(access.auth).__name__)
    )


def handler_of(route: Route) -> str:
    """The action's rule subject, the name ``except_`` and waivers match."""
    return qualified(route)


# What a route reports when no lane was computed.
UNKNOWN_LANE = ("python", "unknown")


def lanes_of(app: Hinoki) -> dict[int, tuple[str, str]]:
    """Lane and reason per route (by identity), as the Rust server would select
    them at worker startup (``server.native_dispatch`` off drives no handler); no
    database is opened. ``reason`` is the code of the first blocker."""
    return {
        key: (decision.lane, decision.reason)
        for key, decision in decisions_of(app).items()
    }


def blocker_dicts(decision: LaneDecision | None) -> list[dict[str, str | None]]:
    """The blockers of a decision with their plain words and fix, for JSON."""
    return [
        {
            "code": blocker.code,
            "detail": blocker.detail,
            "location": blocker.location,
            "text": explain(blocker)[0],
            "fix": explain(blocker)[1],
        }
        for blocker in (decision.blockers if decision else ())
    ]


def explanation_lines(decision: LaneDecision | None) -> list[str]:
    """The ``why`` and ``fix`` lines under a route that is not plainly native."""
    lines = []
    for blocker in decision.blockers if decision else ():
        text, fix = explain(blocker)
        detail = f" ({visible(blocker.detail)})" if blocker.detail else ""
        detail = detail if "(" not in text else ""
        at = f"{visible(blocker.location)}: " if blocker.location else ""
        lines.append(f"    why: {at}{text}{detail}")
        lines.append(f"    fix: {fix or 'none, the Python lane is where it runs'}")
    return lines


def lane_of(decisions: dict[int, LaneDecision], route: Route) -> tuple[str, str]:
    found = decisions.get(id(route))
    return UNKNOWN_LANE if found is None else (found.lane, found.reason)


def lane_fields(decision: LaneDecision | None) -> dict[str, object]:
    """The structured lane fields shared by the CLI and development MCP."""
    lane, reason = (
        UNKNOWN_LANE if decision is None else (decision.lane, decision.reason)
    )
    return {
        "lane": lane,
        "lane_reason": reason,
        "lane_mode": "pipeline" if decision is None else decision.mode,
        "lane_blockers": blocker_dicts(decision),
    }


def explain_route(
    decisions: dict[int, LaneDecision], route: Route, show_lanes: bool
) -> None:
    if show_lanes:
        for line in explanation_lines(decisions.get(id(route))):
            print(line)


def run_snapshot(app: Hinoki, args: argparse.Namespace) -> int:
    """``--output`` writes the lane snapshot, ``--check`` compares with one."""
    try:
        if args.output is not None:
            write_snapshot(app, args.output)
            return 0
        changes = lane_changes(app, read_snapshot(args.check))
    except SnapshotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for change in changes:
        print(change.text(), file=sys.stderr)
    return 1 if any(change.severity == "warning" for change in changes) else 0


def selected(routes: list[Route], path: str, method: str) -> list[Route]:
    chosen = [
        route
        for route in routes
        if route.path.startswith(path) and (not method or route.method == method)
    ]
    return sorted(chosen, key=lambda route: (route.path, route.method))


def run_routes(args: argparse.Namespace) -> int:
    try:
        app = build_app(args.target)
    except (*USAGE_ERRORS, SystemExit) as exc:
        print(
            f"error: cannot load {args.target}: {format_load_error(exc)}",
            file=sys.stderr,
        )
        return 2
    if args.output is not None or args.check is not None:
        return run_snapshot(app, args)
    return list_routes(app, args)


def _body_mode(binding: Binding) -> str:
    body_params = [p for p in binding.params if p.source == "body"]
    if not body_params:
        return "none"
    if any(p.deferred and p.defer_codes for p in body_params):
        return "two_phase"
    if any(p.deferred for p in body_params):
        return "deferred"
    return "eager"


def _has_path_or_query(route: Route, binding: Binding) -> bool:
    return bool(route.forbidden_query) or any(
        p.source in {"path", "query", "queryschema", "filters", "page"}
        for p in binding.params
    )


def _validation_precedence(route: Route, binding: Binding, body_mode: str) -> list[str]:
    stages: list[str] = []
    timing = (
        route.access.user_timing
        if route.access is not None and route.access.user is not None
        else None
    )
    if route.access is not None:
        stages.append("auth")
        if timing == "before_binding":
            stages.append("user_resolution")
    if body_mode == "eager":
        stages.extend(["body_parse", "body_validation"])
    elif body_mode == "two_phase":
        stages.extend(["body_parse", "structural_binding"])
    if _has_path_or_query(route, binding):
        stages.append("path_query_binding")
    if timing == "after_binding":
        stages.append("user_resolution")
    stages.append("handler")
    if body_mode == "deferred":
        stages.extend(["body_parse", "deferred_validation"])
    elif body_mode == "two_phase":
        stages.append("deferred_validation")
    return stages


def _deferred_error_name(route: Route, mode: str) -> str | None:
    choice = route.input_errors
    if choice is None or mode not in {"deferred", "two_phase"}:
        return None
    if choice.deferred is not None:
        return choice.deferred.__name__
    if choice.answer is not None:
        return choice.declares[0].__name__ if choice.declares else None
    fallback = choice.answer_for("body")
    return None if fallback is None else fallback.__name__


def describe_validation(
    route: Route, binding: Binding | None = None
) -> dict[str, object]:
    """Validation mode, deferred semantic rules, and stage precedence of a route."""
    resolved_binding = bind(route) if binding is None else binding
    mode = _body_mode(resolved_binding)
    choice = route.input_errors
    deferred_types = (
        sorted(choice.defer_codes) if choice is not None and mode == "two_phase" else []
    )
    return {
        "body_mode": mode,
        "deferred_types": deferred_types,
        "deferred_error": _deferred_error_name(route, mode),
        "precedence": _validation_precedence(route, resolved_binding, mode),
    }


def list_routes(app: Hinoki, args: argparse.Namespace) -> int:
    """The routes report: JSON, or one text line per route."""
    routes = selected(list(app.routes), args.path, args.method.upper())
    decisions = decisions_of(app) if args.lanes or args.format == "json" else {}
    bindings_by_route = (
        {id(b.route): b for b in getattr(app, "bindings", ())}
        if args.format == "json"
        else {}
    )
    if args.format == "json":
        print(
            jsontext.dumps(
                [
                    {
                        "method": route.method,
                        "path": route.path,
                        "handler": handler_of(route),
                        "access": access_of(route),
                        "public_reason": route.public_reason,
                        "status": route.status,
                        "atomic": route.atomic,
                        "no_transaction_reason": route.no_transaction_reason,
                        "tags": list(route.tags),
                        "inherited": list(route.inherited),
                        "check_host": route.check_host,
                        "security_headers": route.security_headers,
                        "request_id": route.request_id,
                        "validation": describe_validation(
                            route, bindings_by_route.get(id(route))
                        ),
                        **lane_fields(decisions.get(id(route))),
                    }
                    for route in routes
                ],
                indent=2,
            )
        )
        return 0
    if not routes:
        print("no routes match", file=sys.stderr)
        return 1
    print_rows(routes, decisions, args.lanes)
    return 0


def print_rows(
    routes: list[Route], decisions: dict[int, LaneDecision], show_lanes: bool
) -> None:
    """The text report: one aligned line per route, then its markers."""
    style = Style.detect(sys.stdout)
    width = max(len(route.path) for route in routes)
    access_width = max(24, *(len(access_of(route)) for route in routes))
    for route in routes:
        lane, reason = lane_of(decisions, route)
        access, handler = access_of(route), handler_of(route)
        optouts = optout_labels(route.security_headers, route.request_id)
        if style.color:
            suffix = "" if route.check_host else any_host_suffix(style)
            suffix += "".join(f"  {style.paint(label, 'warn')}" for label in optouts)
            suffix += lane_suffix(style, lane, reason) if show_lanes else ""
            row = route_row(
                style, route.method, route.path, width, access, handler, access_width
            )
            print(row + suffix)
            explain_route(decisions, route, show_lanes)
            continue
        suffix = "" if route.check_host else f"  {ANY_HOST}"
        suffix += "".join(f"  {label}" for label in optouts)
        suffix += f"  [{lane}: {reason}]" if show_lanes else ""
        left = f"{route.method:<7} {route.path:<{width}}  {access:<{access_width}}"
        print(f"{left} {handler}{suffix}")
        explain_route(decisions, route, show_lanes)
