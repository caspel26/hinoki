"""Unified effective-policy and execution-lane inspection for a single action."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from hinoki.app import Hinoki
from hinoki.cli.lanesnapshot import decisions_of
from hinoki.cli.routes import access_of, lane_fields
from hinoki.resources import (
    GENERATED,
    CrudBase,
    CrudErrors,
    RowScope,
    UserAttr,
    UserLookup,
    _CrudConfig,
)
from hinoki.routing import Route
from hinoki.rules import qualified
from hinoki.runtime.laneplan import LaneDecision, explain
from hinoki.sourcenames import visible

_CRUD_ERROR_KINDS = ("duplicate", "validation", "not_found", "reference")


def parse_action_selector(selector: str) -> tuple[str, str]:
    """Parse ``METHOD:/path`` (or ``METHOD /path``) into ``(METHOD, /path)``."""
    raw = selector.strip()
    if ":" in raw:
        method, _, path = raw.partition(":")
    elif " " in raw:
        method, _, path = raw.partition(" ")
    else:
        raise ValueError("expected METHOD:/path (for example GET:/notes)")
    verb = method.strip().upper()
    target = path.strip()
    if not verb or not target.startswith("/"):
        raise ValueError("expected METHOD:/path (for example GET:/notes)")
    return verb, target


def find_action(app: Hinoki, selector: str) -> Route | None:
    """Return the route matching ``METHOD:/path``, or ``None``."""
    method, path = parse_action_selector(selector)
    for route in app.routes:
        if route.method == method and route.path == path:
            return route
    return None


def _callable_label(obj: object) -> str:
    return (
        getattr(obj, "__qualname__", None)
        or getattr(obj, "__name__", None)
        or type(obj).__name__
    )


def _describe_user_resolver(resolver: object | None) -> str | None:
    if resolver is None:
        return None
    if isinstance(resolver, UserLookup):
        claim = f", claim={resolver.claim!r}" if resolver.claim else ""
        return f"lookup_user({resolver.model.__name__}, {resolver.column!r}{claim})"
    return _callable_label(resolver)


def _describe_scope_key(scope: RowScope[Any, Any]) -> str | None:
    key = scope._key
    if isinstance(key, UserAttr):
        return f"from_user({key.attr!r})"
    if isinstance(key, str):
        return key
    return _callable_label(key) if callable(key) else None


def _describe_row_scope(scope: RowScope[Any, Any] | None) -> dict[str, Any] | None:
    if scope is None:
        return None
    return {
        "model": scope.model.__name__,
        "column": scope.column,
        "source": scope._source,
        "key": _describe_scope_key(scope),
    }


def _describe_crud_errors(crud_errors: CrudErrors | None) -> dict[str, str] | None:
    if crud_errors is None:
        return None
    mapped: dict[str, str] = {}
    for kind in _CRUD_ERROR_KINDS:
        choice = getattr(crud_errors, kind)
        if choice is not None:
            mapped[kind] = _callable_label(choice)
    return mapped


def _crud_info(route: Route) -> dict[str, Any] | None:
    owner = route.owner
    if not (isinstance(owner, type) and issubclass(owner, CrudBase)):
        return None
    resource = vars(owner).get("resource")
    if not isinstance(resource, _CrudConfig) or not getattr(
        route.handler, GENERATED, False
    ):
        return None
    return {
        "action": route.handler.__name__,
        "model": resource.model.__name__,
        "row_scope": _describe_row_scope(resource.row_scope),
        "owner": resource.owner or None,
        "crud_errors": _describe_crud_errors(resource.errors),
    }


_NATIVE_MODES = {
    "crud": "native (Rust CRUD lane)",
    "driven": "native (Rust-driven async handler)",
}


def _lane_summary(decision: LaneDecision | None) -> str:
    if decision is None:
        return "python (no lane decision)"
    if decision.lane == "native" and not decision.blockers:
        return _NATIVE_MODES.get(decision.mode, f"native ({decision.mode})")
    if decision.blockers:
        first = decision.blockers[0]
        text, _ = explain(first)
        detail = (
            f" ({visible(first.detail)})" if first.detail and "(" not in text else ""
        )
        return f"{decision.lane} ({decision.mode}): {text}{detail}"
    reason = decision.crud_reason or decision.reason
    return f"{decision.lane} ({decision.mode}): {reason}"


def action_policy_fields(route: Route, decision: LaneDecision | None) -> dict[str, Any]:
    """Effective policy, CRUD metadata, and plain-language lane summary."""
    return {
        "access_inherited": "access" in route.inherited,
        "public_reason": route.public_reason,
        "user_resolver": _describe_user_resolver(
            route.access.user if route.access is not None else None
        ),
        "tags": list(route.tags),
        "errors": [err.__name__ for err in route.errors],
        "renderer_names": [type(r).__name__ for r in route.renderers],
        "check_host": route.check_host,
        "security_headers": route.security_headers,
        "request_id": route.request_id,
        "inherited": list(route.inherited),
        "overrode": list(route.overrode),
        "crud": _crud_info(route),
        "lane_summary": _lane_summary(decision),
    }


def describe_action_detail(
    app: Hinoki, route: Route, decision: LaneDecision | None = None
) -> dict[str, Any]:
    """Complete structured summary of one action for CLI and tooling."""
    resolved = decisions_of(app).get(id(route)) if decision is None else decision
    return {
        "method": route.method,
        "path": route.path,
        "handler": qualified(route),
        "status": route.status,
        "access": access_of(route),
        "atomic": route.atomic,
        "renderers": [r.media_type for r in route.renderers],
        **action_policy_fields(route, resolved),
        **lane_fields(resolved),
    }


def _csv_or_none(items: Iterable[str]) -> str:
    values = list(items)
    return ", ".join(values) if values else "none"


def _format_access_line(info: dict[str, Any]) -> str:
    access = str(info["access"])
    if info["access_inherited"]:
        return f"{access} (inherited)"
    if info["public_reason"]:
        return f"{access} (reason: {info['public_reason']})"
    return access


def _append_crud_lines(lines: list[str], crud: dict[str, Any] | None) -> None:
    if crud is None:
        return
    lines.append(f"  crud:             {crud['model']}.{crud['action']}")
    scope = crud["row_scope"]
    if scope is not None:
        key = f", key={scope['key']}" if scope["key"] else ""
        lines.append(
            f"  row_scope:        {scope['model']}.{scope['column']} "
            f"(source={scope['source']}{key})"
        )
    if crud["owner"]:
        lines.append(f"  owner:            {crud['owner']}")
    if crud["crud_errors"]:
        mapped = ", ".join(f"{k}={v}" for k, v in crud["crud_errors"].items())
        lines.append(f"  crud_errors:      {mapped}")


def render_action_text(info: dict[str, Any]) -> str:
    """Format ``describe_action_detail`` output as human-readable text."""
    renderers = ", ".join(
        f"{name} ({media})"
        for name, media in zip(info["renderer_names"], info["renderers"], strict=True)
    )
    lines = [
        f"Action {info['method']} {info['path']}  ({info['handler']})",
        f"  status:           {info['status']}",
        f"  access:           {_format_access_line(info)}",
    ]
    if info["user_resolver"]:
        lines.append(f"  user:             {info['user_resolver']}")
    lines.extend(
        [
            f"  atomic:           {info['atomic']}",
            f"  tags:             {_csv_or_none(info['tags'])}",
            f"  errors:           {_csv_or_none(info['errors'])}",
            f"  renderers:        {renderers or 'none'}",
            f"  check_host:       {info['check_host']}",
            f"  security_headers: {info['security_headers']}",
            f"  request_id:       {info['request_id']}",
        ]
    )
    if info["inherited"]:
        lines.append(f"  inherited:        {', '.join(info['inherited'])}")
    if info["overrode"]:
        lines.append(f"  overrode:         {', '.join(info['overrode'])}")
    _append_crud_lines(lines, info["crud"])
    lines.append(f"  lane:             {info['lane_summary']}")
    for blocker in info["lane_blockers"]:
        at = f"{visible(blocker['location'])}: " if blocker["location"] else ""
        lines.append(f"    why: {at}{blocker['text']}")
        fix = blocker["fix"] or "none, the Python lane is where it runs"
        lines.append(f"    fix: {fix}")
    return "\n".join(lines) + "\n"
