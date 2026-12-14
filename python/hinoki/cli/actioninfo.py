"""Unified effective-policy and execution-lane inspection for a single action."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from hinoki.app import Hinoki
from hinoki.cli.lanesnapshot import decisions_of
from hinoki.cli.routes import access_of, describe_validation, lane_fields
from hinoki.http.cors import Cors
from hinoki.idempotency import Idempotency
from hinoki.ratelimit import RateLimit, RateLimitPolicy
from hinoki.resources import (
    GENERATED,
    CrudBase,
    CrudErrors,
    RowScope,
    SoftDeleteMixin,
    UserAttr,
    UserLookup,
    _CrudConfig,
    audit_providers,
    hook_providers,
    owner_providers,
)
from hinoki.routing import Route
from hinoki.rules import qualified
from hinoki.runtime.binding import Binding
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


def _schema_names(resource: _CrudConfig) -> dict[str, str]:
    schemas = {
        "read": resource.read,
        "detail": resource.detail,
        "create": resource.create,
        "update": resource.update,
    }
    return {kind: schema.__name__ for kind, schema in schemas.items() if schema}


def _describe_providers(owner: type[CrudBase], resource: _CrudConfig) -> dict[str, Any]:
    """Which class supplied the schemas, access, query and each hook."""
    declared = qualified_class(owner)
    hooks = {
        name: qualified_class(provider) if provider else "default"
        for name, provider in hook_providers(owner).items()
    }
    return {
        "declared_by": declared,
        "schemas": {"from": declared, **_schema_names(resource)},
        "access": {"from": declared},
        "query": {
            "get_queryset": hooks["get_queryset"],
            "row_scope": _describe_row_scope(resource.row_scope),
            "row_scope_from": {
                attr: qualified_class(provider)
                for attr, provider in owner_providers(owner).items()
            }
            or "crud(scope=...)"
            if resource.row_scope is not None
            else None,
        },
        "hooks": hooks,
        "audit_from": {
            name: qualified_class(provider)
            for name, provider in (audit_providers(owner) or {}).items()
        }
        or None,
        "restore_from": qualified_class(SoftDeleteMixin)
        if issubclass(owner, SoftDeleteMixin)
        else None,
    }


def qualified_class(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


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
        "providers": _describe_providers(owner, resource),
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


def _describe_cors(cors: Cors | None) -> dict[str, Any] | None:
    if cors is None:
        return None
    return {
        "origins": list(cors.origins),
        "credentials": cors.credentials,
        "methods": list(cors.methods),
    }


def _describe_idempotency(policy: Idempotency | None) -> dict[str, Any] | None:
    if policy is None:
        return None
    return {
        "header": policy.header,
        "required": policy.required,
        "scope": policy.scope,
        "ttl": policy.ttl,
    }


def _describe_rate_limit(policy: RateLimitPolicy | None) -> dict[str, Any] | None:
    if policy is None:
        return None
    if isinstance(policy, RateLimit):
        key = policy.key if isinstance(policy.key, str) else _callable_label(policy.key)
        return {
            "limit": policy.limit,
            "window": policy.window,
            "key": key,
            "scope": policy.scope,
            "on_error": policy.on_error,
        }
    return {"policy": type(policy).__name__}


def _user_timing(route: Route) -> str | None:
    if route.access is None or route.access.user is None:
        return None
    return route.access.user_timing


def _renderers_origin(route: Route) -> str | None:
    """Name of the ``API`` class in ``route.owner``'s MRO that provided its
    inherited ``renderers``, or ``None`` when not inherited from an ``API``."""
    if "renderers" not in route.inherited or route.owner is None:
        return None
    origin: str | None = None
    for klass in route.owner.__mro__:
        defaults = getattr(klass, "__action_defaults__", None)
        if defaults is not None and defaults.renderers == route.renderers:
            # Keep walking up while a base also has the exact same renderers so
            # we report the class where they were declared.
            origin = klass.__name__
            continue
        if origin is not None:
            return origin
    return origin


def action_policy_fields(
    route: Route, decision: LaneDecision | None, binding: Binding | None = None
) -> dict[str, Any]:
    """Effective policy, CRUD metadata, and plain-language lane summary."""
    return {
        "access_inherited": "access" in route.inherited,
        "public_reason": route.public_reason,
        "user_resolver": _describe_user_resolver(
            route.access.user if route.access is not None else None
        ),
        "user_timing": _user_timing(route),
        "no_transaction_reason": route.no_transaction_reason,
        "head": route.head,
        "cors": _describe_cors(route.cors),
        "idempotent": _describe_idempotency(route.idempotent),
        "rate_limit": _describe_rate_limit(route.rate_limit),
        "middleware_count": len(route.middleware),
        "tags": list(route.tags),
        "errors": [err.__name__ for err in route.errors],
        "renderer_names": [type(r).__name__ for r in route.renderers],
        "renderers_inherited": "renderers" in route.inherited,
        "renderers_from": _renderers_origin(route),
        "check_host": route.check_host,
        "security_headers": route.security_headers,
        "request_id": route.request_id,
        "inherited": list(route.inherited),
        "overrode": list(route.overrode),
        "crud": _crud_info(route),
        "validation": describe_validation(route, binding),
        "lane_summary": _lane_summary(decision),
    }


def describe_action_detail(
    app: Hinoki, route: Route, decision: LaneDecision | None = None
) -> dict[str, Any]:
    """Complete structured summary of one action for CLI and tooling."""
    resolved = decisions_of(app).get(id(route)) if decision is None else decision
    binding = next((b for b in app.bindings if b.route is route), None)
    return {
        "method": route.method,
        "path": route.path,
        "handler": qualified(route),
        "status": route.status,
        "access": access_of(route),
        "atomic": route.atomic,
        "renderers": [r.media_type for r in route.renderers],
        **action_policy_fields(route, resolved, binding),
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
    providers = crud["providers"]
    schemas = {k: v for k, v in providers["schemas"].items() if k != "from"}
    lines.append(
        f"  schemas:          {', '.join(f'{k}={v}' for k, v in schemas.items())} "
        f"(crud(...) on {providers['declared_by']})"
    )
    lines.append(f"  access from:      crud(...) on {providers['declared_by']}")
    lines.append(
        f"  query:            get_queryset from {providers['query']['get_queryset']}"
    )
    origin = providers["query"]["row_scope_from"]
    if isinstance(origin, dict):
        lines.append(
            "  scope from:       "
            + ", ".join(f"{attr} from {cls}" for attr, cls in origin.items())
        )
    if providers["restore_from"]:
        lines.append(f"  restore:          {providers['restore_from']} (update access)")
    if providers["audit_from"]:
        lines.append(
            "  audit:            "
            + ", ".join(f"{k} from {v}" for k, v in providers["audit_from"].items())
        )
    customised = {k: v for k, v in providers["hooks"].items() if v != "default"}
    lines.append(
        "  hooks:            "
        + (", ".join(f"{k} from {v}" for k, v in customised.items()) or "all default")
    )


def _append_policy_lines(lines: list[str], info: dict[str, Any]) -> None:
    if info["no_transaction_reason"]:
        lines.append(f"  no_transaction:   {info['no_transaction_reason']}")
    if info["head"] is not None:
        lines.append(f"  head:             {info['head']}")
    cors = info["cors"]
    if cors is not None:
        creds = " (credentials)" if cors["credentials"] else ""
        lines.append(f"  cors:             {', '.join(cors['origins'])}{creds}")
    idem = info["idempotent"]
    if idem is not None:
        req = ", required" if idem["required"] else ""
        lines.append(
            f"  idempotent:       {idem['header']} "
            f"(scope={idem['scope']}, ttl={idem['ttl']}s{req})"
        )
    limit = info["rate_limit"]
    if limit is not None:
        if "limit" in limit:
            lines.append(
                f"  rate_limit:       {limit['limit']}/{limit['window']:g}s "
                f"(key={limit['key']}, on_error={limit['on_error']})"
            )
        else:
            lines.append(f"  rate_limit:       {limit['policy']}")
    if info["middleware_count"]:
        lines.append(f"  middleware:       {info['middleware_count']}")


def _renderers_lines(info: dict[str, Any]) -> list[str]:
    renderers = ", ".join(
        f"{name} ({media})"
        for name, media in zip(info["renderer_names"], info["renderers"], strict=True)
    )
    renderers_line = renderers or "none"
    if info.get("renderers_inherited"):
        renderers_line = f"{renderers_line} (inherited)"
    lines = [f"  renderers:        {renderers_line}"]
    if info.get("renderers_from"):
        lines.append(f"  renderers from:   {info['renderers_from']}")
    return lines


def render_action_text(info: dict[str, Any]) -> str:
    """Format ``describe_action_detail`` output as human-readable text."""
    lines = [
        f"Action {info['method']} {info['path']}  ({info['handler']})",
        f"  status:           {info['status']}",
        f"  access:           {_format_access_line(info)}",
    ]
    if info["user_resolver"]:
        lines.append(f"  user:             {info['user_resolver']}")
    if info["user_timing"]:
        lines.append(f"  user_timing:      {info['user_timing']}")
    lines.append(f"  atomic:           {info['atomic']}")
    _append_policy_lines(lines, info)
    lines.extend(
        [
            f"  tags:             {_csv_or_none(info['tags'])}",
            f"  errors:           {_csv_or_none(info['errors'])}",
            *_renderers_lines(info),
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
    validation = info["validation"]
    if validation["body_mode"] != "none":
        lines.append(f"  validation:       {validation['body_mode']}")
        if validation["deferred_types"]:
            lines.append(
                f"  deferred_types:   {', '.join(validation['deferred_types'])}"
            )
        if validation["deferred_error"]:
            lines.append(f"  deferred_error:   {validation['deferred_error']}")
        lines.append(f"  precedence:       {' -> '.join(validation['precedence'])}")
    lines.append(f"  lane:             {info['lane_summary']}")
    for blocker in info["lane_blockers"]:
        at = f"{visible(blocker['location'])}: " if blocker["location"] else ""
        lines.append(f"    why: {at}{blocker['text']}")
        fix = blocker["fix"] or "none, the Python lane is where it runs"
        lines.append(f"    fix: {fix}")
    return "\n".join(lines) + "\n"
