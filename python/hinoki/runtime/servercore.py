"""Build the native request classifier (``core.ServerCore``) from a pipeline.

The classifier answers what needs no Python (not ready, oversized requests,
overload, and, when no host/CORS/HTTPS-redirect policy is configured, unknown
paths and wrong methods) and queues everything else for the pipeline. Everything
it needs is computed here once, at startup, from the same objects the Python
path uses, so the two cannot describe different applications.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import Any

from hinoki import core
from hinoki.auth import cookie_auth
from hinoki.context import request_id
from hinoki.errors import ErrorFormatter, Forbidden, Unauthorized, formatter_statuses
from hinoki.events import AuthRejected, EventBus
from hinoki.parsers import is_native_parser
from hinoki.renderers import is_native_renderer
from hinoki.routing import STATIC_ATTR
from hinoki.runtime.answers import returns_answer
from hinoki.runtime.binding import (
    BODY_METHODS,
    EMPTY,
    PATH_PARAM,
    Binding,
    Param,
    filled_default,
)
from hinoki.runtime.crudplan import (
    CrudPlanSelection,
    auth_snapshot,
    claims_access_is_plain,
    native_claims_auth,
    select_crud_plan,
)
from hinoki.runtime.origins import CorsPolicy
from hinoki.runtime.pipeline import Pipeline, docs_response
from hinoki.runtime.responses import (
    RETRY_LATER,
    HTTPError,
    Response,
    format_http_error,
    public_error,
)
from hinoki.runtime.security import PolicyPairs

log = logging.getLogger("hinoki.server")

# Rendered request id used as a splice point; mirrors `kiso::early::SENTINEL`.
SENTINEL = "0123456789abcdeffedcba9876543210"

EARLY_ERRORS: dict[str, tuple[int, str, list[tuple[bytes, bytes]] | None]] = {
    "uri_too_long": (HTTPStatus.REQUEST_URI_TOO_LONG, "uri_too_long", None),
    "headers_too_large": (
        HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE,
        "headers_too_large",
        None,
    ),
    "not_ready": (HTTPStatus.SERVICE_UNAVAILABLE, "not_ready", RETRY_LATER),
    "overloaded": (HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER),
    "not_found": (HTTPStatus.NOT_FOUND, "not_found", None),
    # The `allow` header is added per request by the classifier.
    "method_not_allowed": (
        HTTPStatus.METHOD_NOT_ALLOWED,
        "method_not_allowed",
        None,
    ),
    # HTTP/1.1 without exactly one Host header (RFC 9112 3.2).
    "bad_host": (HTTPStatus.BAD_REQUEST, "bad_host", None),
    "disallowed_host": (HTTPStatus.BAD_REQUEST, "disallowed_host", None),
    # An unacceptable RFC 7239 Forwarded header from a trusted proxy.
    "bad_forwarded": (HTTPStatus.BAD_REQUEST, "bad_forwarded", None),
    "cors_origin_denied": (HTTPStatus.FORBIDDEN, "cors_origin_denied", None),
    # The upgrade headers of a 426 are added by the classifier.
    "bad_upgrade": (HTTPStatus.BAD_REQUEST, "bad_upgrade", None),
    "upgrade_required": (HTTPStatus.UPGRADE_REQUIRED, "upgrade_required", None),
}


def early_bodies(
    formatter: ErrorFormatter | None = None,
) -> list[tuple[str, int, bytes, list[tuple[bytes, bytes]]]]:
    """The status, headers and body of each early answer, rendered by ``HTTPError``
    and ``error_formatter`` (if any) with the sentinel as request id."""
    token = request_id.set(SENTINEL)
    try:
        rendered: list[tuple[str, Response]] = [
            (
                kind,
                format_http_error(HTTPError(status, error, headers), formatter),
            )
            for kind, (status, error, headers) in EARLY_ERRORS.items()
        ]
        rendered.extend(
            [
                (
                    "invalid_query",
                    format_http_error(
                        HTTPError(
                            HTTPStatus.BAD_REQUEST,
                            "invalid_query",
                            message="malformed query string",
                        ),
                        formatter,
                    ),
                ),
                (
                    "not_acceptable",
                    format_http_error(
                        HTTPError(
                            HTTPStatus.NOT_ACCEPTABLE,
                            "not_acceptable",
                            available="application/json",
                        ),
                        formatter,
                    ),
                ),
                *(
                    (kind, public_error(error, formatter))
                    for kind, error in (
                        ("unauthorized", Unauthorized()),
                        ("invalid_credentials", Unauthorized("Invalid credentials.")),
                        ("forbidden", Forbidden()),
                    )
                ),
            ]
        )
        return [
            (kind, resp.status, resp.body, list(resp.headers))
            for kind, resp in rendered
        ]
    finally:
        request_id.reset(token)


def claims_route_access(binding: Binding, events: EventBus) -> Any:
    """The route's access policy when Rust can authenticate it, else ``None``:
    Python authenticates a route whose refusals ``AuthRejected`` handlers watch,
    since Rust answers its own ``401`` and ``403``."""
    access = binding.route.access
    if (
        access is not None
        and native_handler_eligible(binding)
        and claims_access_is_plain(access, binding.route.method)
        and not events.listening(AuthRejected)
    ):
        return access
    return None


def route_auth_state(access: Any) -> tuple[object, ...]:
    """What Rust copied from the provider, to notice a later change."""
    return (auth_snapshot(access), access.auth.challenge)


def route_auth_of(
    pipeline: Pipeline,
) -> list[tuple[int, core._ClaimsAuth, bytes | None]]:
    """The claims-only provider of every native route that Rust authenticates,
    with the challenge Python puts on its ``401``."""
    found = []
    for action, binding in enumerate(pipeline.bindings):
        access = claims_route_access(binding, pipeline.events)
        claims = native_claims_auth(access) if access is not None else None
        if claims is not None:
            challenge = access.auth.challenge
            found.append((action, claims, challenge.encode() if challenge else None))
    return found


def route_auth_stale(
    binding: Binding, access: Any, state: tuple[object, ...], events: EventBus
) -> bool:
    """Whether the route's access or its provider no longer is what Rust holds."""
    return (
        binding.route.access is not access
        or claims_route_access(binding, events) is None
        or route_auth_state(access) != state
    )


def route_spec(
    action: int, binding: Binding, crud_plan: core._CrudPlan | None
) -> core.RouteSpec:
    route = binding.route
    owner = route.owner
    native_handler = native_handler_eligible(binding)
    native_inputs = (
        [
            (param.source, param.name, param.default is not EMPTY, param.kind)
            for param in binding.params
            if param.source not in {"body", "principal", "resource", "queryschema"}
        ]
        if native_handler
        else []
    )
    return (
        action,
        route.method,
        route.path,
        binding.needs_body,
        route.access is not None,
        [renderer.media_type for renderer in route.renderers],
        int(route.status),
        [(str(k), str(v)) for k, v in getattr(owner, "response_headers", ())],
        route.atomic,
        binding.takes_request,
        (native_handler, native_inputs),
        crud_plan,
    )


def native_input_supported(param: Param) -> bool:
    """Whether Rust converts this input as the built-in converter does."""
    if param.source == "path":
        return param.default is EMPTY
    return (
        param.source == "query"
        and param.bound is None  # only Python runs the constraints
        and not param.lax  # nor the lax reading
        and (param.default is EMPTY or filled_default(param))
    )


def input_gate_code(param: Param) -> str:
    """Why Rust does not convert this input itself."""
    if param.source == "query" and param.bound is not None:
        return "constrained_query_parameter"
    if param.lax:
        return "lax_query_parameter"
    return "unsupported_input"


def route_guarded(binding: Binding) -> bool:
    """Whether Python must see the headers or the peer before the handler: for
    credentials, the rate limit, or the ``Accept`` choice among renderers."""
    route = binding.route
    return (
        route.access is not None
        or route.rate_limit is not None
        or binding.query_param is not None
        or len(route.renderers) > 1
    )


def stock_owner(owner: type) -> bool:
    """Creating the class-API instance runs no application code: it keeps
    ``object``'s constructor, so a request may build it wherever its handler is
    driven."""
    return type(owner) is type and all(
        "__init__" not in vars(base) and "__new__" not in vars(base)
        for base in owner.__mro__[:-1]
    )


def needs_cookie_origin(binding: Binding) -> bool:
    """Whether an unsafe route must use the pipeline's cookie origin check."""
    route = binding.route
    return (
        route.method not in {"GET", "HEAD", "OPTIONS"}
        and route.access is not None
        and cookie_auth(route.access.auth)
    )


def owner_headers(owner: type) -> tuple[tuple[str, str], ...]:
    return tuple(getattr(owner, "response_headers", ()))


def contract_gates(binding: Binding) -> list[tuple[str, str]]:
    """Forbidden query keys and typed replies are checked in Python."""
    gates = []
    if binding.route.forbidden_query:
        gates.append(("forbidden_query", ", ".join(binding.route.forbidden_query)))
    if returns_answer(binding.return_hint):
        gates.append(("typed_answers", ""))
    deferred = [p.name for p in binding.params if p.deferred]
    if deferred:
        gates.append(("deferred_body", ", ".join(deferred)))
    return gates


def route_gates(binding: Binding) -> list[tuple[str, str]]:
    """The route-level reasons the native response path is closed."""
    route = binding.route
    gates = []
    if route.middleware:
        gates.append(("middleware", ""))
    if route.idempotent is not None:  # the key is claimed and replayed in Python
        gates.append(("idempotent", ""))
    if route.deprecated:  # the Python pipeline adds its header and its reminder
        gates.append(("deprecated", ""))
    if route.access is not None and route.access.user_timing == "after_binding":
        gates.append(("post_binding_user", ""))
    if binding.streams:
        gates.append(("streamed_response", ""))
    gates.extend(contract_gates(binding))
    if needs_cookie_origin(binding):
        gates.append(("cookie_origin_check", ""))
    owner = route.owner
    if owner is not None and not stock_owner(owner):
        gates.append(("class_constructor", owner.__name__))
    elif owner is not None and owner_headers(owner):
        gates.append(("class_response_headers", owner.__name__))
    return gates


def shape_gates(binding: Binding) -> list[tuple[str, str]]:
    """The body, parser and renderer reasons the native response path is closed."""
    route = binding.route
    gates = []
    if route.method in BODY_METHODS:
        if binding.body_param is None or binding.query_param is not None:
            gates.append(("body_shape", ""))
        custom = [type(p).__name__ for p in route.parsers if not is_native_parser(p)]
        if custom:
            gates.append(("custom_parser", ", ".join(custom)))
    elif route.method not in {"GET", "DELETE"} or binding.needs_body:
        gates.append(("body_shape", ""))  # pragma: no cover - refused at registration
    custom = [type(r).__name__ for r in route.renderers if not is_native_renderer(r)]
    if custom:
        gates.append(("custom_renderer", ", ".join(custom)))
    if route.on_not_acceptable is not None:
        gates.append(("on_not_acceptable", ""))
    return gates


def input_gates(binding: Binding) -> list[tuple[str, str]]:
    """The handler-input reasons the native response path is closed."""
    gates = []
    for param in binding.params:
        supported = (
            (param.source in {"path", "query"} and native_input_supported(param))
            or param is binding.body_param
            or param is binding.query_param
            or (param.source == "principal" and param.name == binding.principal_name)
            or param.source == "resource"
        )
        if supported:
            continue
        code = input_gate_code(param)
        gates.append((code, param.name))
    bound_path_names = {p.name for p in binding.params if p.source == "path"}
    if bound_path_names != set(PATH_PARAM.findall(binding.route.path)):
        gates.append(("path_params_mismatch", ""))
    if binding.needs_session:
        gates.append(("needs_session", ""))
    if binding.takes_request:
        gates.append(("takes_request", ""))
    return gates


def native_handler_blockers(binding: Binding) -> list[tuple[str, str]]:
    """Every ``(code, detail)`` reason the route cannot take the automatic native
    response path; empty when it can."""
    return route_gates(binding) + shape_gates(binding) + input_gates(binding)


def native_handler_eligible(binding: Binding) -> bool:
    """Select the automatic native response path for a simple GET or DELETE, or
    for a body method with one ``Schema`` body and only built-in parsers."""
    return not native_handler_blockers(binding)


STATIC_ERROR_STATUSES = frozenset({304, 404, 416})


def error_formatter_statuses(pipeline: Pipeline) -> list[int] | None:
    """The HTTP status codes the application's formatter covers, or ``None``
    when unscoped (``[]`` when no custom formatter is set)."""
    statuses = formatter_statuses(pipeline.app.errors.formatter)
    return None if statuses is None else sorted(statuses)


def static_blockers(binding: Binding, pipeline: Pipeline) -> list[tuple[str, str]]:
    """Why a static mount's route needs Python; empty when Rust answers it.
    Application middleware is folded into every route, so it is seen here."""
    route = binding.route
    gates = []
    if route.access is not None:
        gates.append(("static_access", ""))
    if route.middleware:
        gates.append(("middleware", ""))
    if route.rate_limit is not None:
        gates.append(("rate_limit", ""))
    statuses = formatter_statuses(pipeline.app.errors.formatter)
    if statuses is None or bool(statuses & STATIC_ERROR_STATUSES):
        gates.append(("error_formatter", ""))
    return gates


def static_mounts_of(pipeline: Pipeline) -> list[tuple[int, core.StaticManifest]]:
    """The manifest of each public static mount that Rust answers, by action."""
    found = []
    for action, binding in enumerate(pipeline.bindings):
        static = getattr(binding.route.handler, STATIC_ATTR, None)
        if static is not None and not static_blockers(binding, pipeline):
            found.append((action, static.manifest))
    return found


def cors_of(
    pipeline: Pipeline,
) -> tuple[bool, list[bytes], bool, bytes, list[tuple[bytes, bytes]]] | None:
    """The CORS policy as the classifier needs it to decorate its own answers."""
    return cors_spec(pipeline.cors)


def cors_spec(
    policy: CorsPolicy | None,
) -> tuple[bool, list[bytes], bool, bytes, list[tuple[bytes, bytes]]] | None:
    if policy is None:
        return None
    origins = sorted(origin.encode("ascii") for origin in policy.origins)
    return (
        policy.any_origin,
        origins,
        policy.credentials,
        policy.expose,
        list(policy.preflight),
    )


def route_cors_of(
    pipeline: Pipeline,
) -> list[tuple[int, tuple[bool, list[bytes], bool, bytes, list[tuple[bytes, bytes]]]]]:
    """The CORS policy of each route that declares its own, by action number."""
    found = []
    for action, policy in enumerate(pipeline.route_cors):
        spec = cors_spec(policy)
        if spec is not None:
            found.append((action, spec))
    return found


def websockets_of(pipeline: Pipeline) -> list[core.WebSocketSpec]:
    """The WebSocket routes in declaration order, which is their action number,
    with the limits Rust enforces for each."""
    runtime = pipeline.app.runtime
    return [
        core.WebSocketSpec(
            route.path,
            [origin.encode("ascii") for origin in route.origins],
            route.max_message_bytes or runtime.ws_max_message_bytes,
            runtime.ws_queue,
            runtime.ws_ping_interval,
            runtime.ws_pong_timeout,
            route.idle_timeout,
            runtime.ws_close_timeout,
            runtime.request_timeout,
        )
        for route in pipeline.websockets
    ]


def hosts_of(pipeline: Pipeline) -> tuple[list[bytes], list[bytes]] | None:
    """The normalized host policy as immutable ASCII byte snapshots."""
    policy = pipeline.hosts
    if policy is None:
        return None
    return (
        sorted(host.encode("ascii") for host in policy.exact),
        [host.encode("ascii") for host in policy.suffixes],
    )


def static_pages_of(
    pipeline: Pipeline,
) -> list[tuple[str, list[tuple[bytes, bytes]], bytes]]:
    """The OpenAPI document and documentation pages as the answers the Python
    pipeline would give, so Rust can serve them without crossing into Python."""
    pages = []
    url = pipeline.app.openapi_url
    if pipeline.document is not None and url is not None:
        answer = Response.json(HTTPStatus.OK, pipeline.document)
        pages.append((url, list(answer.headers), answer.body))
    for path, page in pipeline.docs.items():
        answer = docs_response(page)
        pages.append((path, list(answer.headers), answer.body))
    return pages


def log_crud_refusal(
    binding: Binding, selection: CrudPlanSelection | None, reason: str
) -> None:
    """Name the reason a generated CRUD route stays on the Python lane, so a
    model that misses the native lane is visible at startup."""
    if selection is None and reason not in {"", "not_generated_crud_action"}:
        log.debug(
            "generated CRUD route %s %s uses the Python lane: %s",
            binding.route.method,
            binding.route.path,
            reason,
        )


def route_answers_of(pipeline: Pipeline) -> list[tuple[int, bool, bool]]:
    """``(action, security_headers, request_id)`` of each route that opts out
    or sits in a ``Mount`` with its own header exclusion."""
    return [
        (action, answer.security_headers, answer.request_id)
        for action, answer in enumerate(pipeline.route_answers)
        if answer is not None
    ]


def scoped_policies_of(pipeline: Pipeline) -> list[tuple[int, PolicyPairs]]:
    """The full and bare policies of each route whose ``Mount`` names its own
    header exclusion."""
    return [
        (action, pipeline.scopes.pairs(answer.excluded, None))
        for action, answer in enumerate(pipeline.route_answers)
        if answer is not None and answer.excluded is not None
    ]


def status_policies_of(pipeline: Pipeline) -> list[tuple[int, PolicyPairs]]:
    """The full and bare policies of each ``security.status_exclusions`` status."""
    return [
        (status, pipeline.scopes.pairs(None, status))
        for status in pipeline.scopes.statuses
    ]


def build_server_core(
    pipeline: Pipeline, *, render_formatter: bool = True
) -> core.ServerCore:
    """The classifier for one worker. It starts not ready; the lifespan flips it."""
    app = pipeline.app
    runtime = app.runtime
    python_paths = [*pipeline.docs]
    if pipeline.document is not None and app.openapi_url is not None:
        python_paths.append(app.openapi_url)
    selections: list[CrudPlanSelection | None] = []
    reasons: list[str] = []
    routes = []
    for index, binding in enumerate(pipeline.bindings):
        try:
            selection, reason = select_crud_plan(binding, pipeline)
        except Exception:
            log.warning(
                "native CRUD plan selection failed for %s %s; using the Python path",
                binding.route.method,
                binding.route.path,
                exc_info=True,
            )
            selection, reason = None, "native_plan_build_failed"
        log_crud_refusal(binding, selection, reason)
        selections.append(selection)
        reasons.append(reason)
        routes.append(route_spec(index, binding, selection.plan if selection else None))
    pipeline.crud_plan_selections = selections
    pipeline.crud_plan_reasons = reasons
    return core.ServerCore(
        routes,
        early_bodies(app.errors.formatter if render_formatter else None),
        (pipeline.policy[False], pipeline.policy[True]),
        pipeline.request_id_name,
        pipeline.request_id_prefix,
        limits=(
            runtime.max_query_bytes,
            runtime.max_header_bytes,
            runtime.max_body_bytes,
            4 * (runtime.sync_workers + runtime.sync_queue),
        ),
        request_timeout_ms=max(1, round(runtime.request_timeout * 1000)),
        trust_request_id=pipeline.trust_request_id,
        python_paths=python_paths,
        cors=cors_of(pipeline),
        # Canonical CIDRs from the same objects the Python path matches against.
        trusted_proxies=[str(network) for network in pipeline.trusted_proxies],
        startup_path=pipeline.startup_url,
        startup_body=(
            pipeline.startup_response.body
            if pipeline.startup_response is not None
            else b""
        ),
        hosts=hosts_of(pipeline),
        host_exempt=sorted(pipeline.host_exempt),
        route_answers=route_answers_of(pipeline),
        headless=[
            index
            for index, binding in enumerate(pipeline.bindings)
            if binding.route.head is False
        ],
        bare_policies=(pipeline.bare_policy[False], pipeline.bare_policy[True]),
        redirect_https=pipeline.security.redirect_https,
        static_pages=static_pages_of(pipeline),
        route_auth=route_auth_of(pipeline),
        route_cors=route_cors_of(pipeline),
        websockets=websockets_of(pipeline),
        ws_connections=runtime.max_websockets,
        trust_forwarded_host=pipeline.proxy_policy.trusts_forwarded_host(),
        read_forwarded=pipeline.proxy_policy.reads_forwarded(),
        error_formatter_statuses=error_formatter_statuses(pipeline),
        static_mounts=static_mounts_of(pipeline),
        scoped_policies=scoped_policies_of(pipeline),
        status_policies=status_policies_of(pipeline),
        host_refusal_policies=pipeline.scopes.host_refusal_headers(),
    )
