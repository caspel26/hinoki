"""The per-request pipeline shared by every transport.

``Pipeline`` owns one worker's request state: the policies, the routing and
binding tables, the executor and the module lifespan. A transport (today the
ASGI adapter) hands it a scope-shaped request and a body source and writes back
the ``Response`` it returns, with every header already assembled, so error
translation, timeouts, request ids, context variables, transaction ordering and
header policy exist once. The handlers and this pipeline run in Python.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import ipaddress
import itertools
import logging
import secrets
import time
from collections import ChainMap
from collections.abc import (
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from http import HTTPStatus
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast
from urllib.parse import unquote

from hinoki import context, core, journal
from hinoki.ai.llms import render_llms
from hinoki.auth import Caller, _LazyHeaders, cookie_auth_present
from hinoki.cache import Cache, cache_var
from hinoki.context import request_id
from hinoki.db import Database, Deadlock, StaleRow
from hinoki.docsui import CSP, Page, llms_pages
from hinoki.docsui import pages as docs_pages
from hinoki.errors import (
    MAX_RETRY_AFTER,
    Conflict,
    ErrorDetail,
    FieldError,
    InvalidBody,
    RegistrationError,
    TooManyRequests,
    ValidationError,
)
from hinoki.events import RateLimited, events_var, listener
from hinoki.http.answer import Answer
from hinoki.http.middleware import MiddlewareRequest
from hinoki.http.request import Request, media_type
from hinoki.http.response import Redirect, encode_header
from hinoki.http.response import Response as HandlerResponse
from hinoki.http.security import normalized_origin, same_site_origin
from hinoki.http.stream import File, Streamed
from hinoki.idempotency import (
    Idempotency,
    request_fingerprint,
    storage_key_for,
    validate_idempotency_key,
)
from hinoki.mail import Mailer, mailer_var
from hinoki.modules import ModuleContext
from hinoki.orm.context import database_var
from hinoki.orm.links import check_resolved
from hinoki.orm.projection import _ProjectedItem, _ProjectedList, _ProjectedPage
from hinoki.pagination import CursorPage, OffsetPage
from hinoki.pagination import Page as ResultPage
from hinoki.parsers import JSONParser, Parser, choose, is_native_parser
from hinoki.ratelimit import RateLimit, RateLimitContext
from hinoki.renderers import (
    JSONRenderer,
    RedirectRenderer,
    Renderer,
    XMLRenderer,
    is_default_json_renderer,
    negotiate,
    not_acceptable_message,
)
from hinoki.routing import REPEATABLE, Found, Route
from hinoki.runtime.answers import answer_headers, answer_status, other_body
from hinoki.runtime.binding import (
    BODY_METHODS,
    Binding,
    Param,
    RequestData,
    parse_query,
)
from hinoki.runtime.crudfailures import crud_error_plan
from hinoki.runtime.deprecation import Reminders
from hinoki.runtime.endings import handler_error, unwinding
from hinoki.runtime.executor import ExecutorSaturated, SyncExecutor
from hinoki.runtime.inline import RequestDeadline, run_inline
from hinoki.runtime.inputerrors import input_answer
from hinoki.runtime.lifespan import Lifespan
from hinoki.runtime.origins import (
    ALLOW_ORIGIN,
    CorsPolicy,
    HostPolicy,
    host_trusting_feature,
)
from hinoki.runtime.proxy import (
    NativeProxyPolicy,
    build_proxy_policy,
    effective_client,
    effective_scope,
    forwarded_refused,
    inbound_request_id_checked,
)
from hinoki.runtime.requests import (
    Scope,
    admit_native,
    authorize,
    build_request,
    decode_params,
    plain_data,
    resolve_user,
)
from hinoki.runtime.responsecheck import ResponseContractError
from hinoki.runtime.responses import (
    BODYLESS,
    RETRY_LATER,
    HTTPError,
    Response,
    SparseResult,
    StreamHandle,
    error_response,
    error_response_now,
    format_http_error,
)
from hinoki.runtime.security import (
    HeaderScopes,
    RouteAnswer,
    https_redirect,
    names_of,
)
from hinoki.runtime.streaming import (
    Streams,
    declared_length,
    discard,
    discard_answer,
)
from hinoki.runtime.websockets import Admitted
from hinoki.runtime.websockets import admit as admit_handshake
from hinoki.runtime.websockets import needs_session as websocket_needs_session
from hinoki.runtime.websockets import run as run_session
from hinoki.schema import Schema, encode
from hinoki.sessions import Session, SessionSettings, SessionStore
from hinoki.settings import ANY, AppSettings, SecuritySettings
from hinoki.sources import Deferred
from hinoki.tracing import Span, TraceContext, TracingModule
from hinoki.websocket import Transport, WebSocketRoute

if TYPE_CHECKING:
    from hinoki.app import Hinoki
    from hinoki.idempotency import IdempotencyStorage
    from hinoki.ratelimit import RateLimitPolicy

log = logging.getLogger("hinoki.runtime")

# A route the transport matched: the action number and decoded path parameters.
# `None` is the private marker for a path decoding error, deferred until after
# the pipeline's early host/CORS/redirect/docs policies.
MatchedRoute = tuple[int, dict[str, str] | None]
# How often a generated write is run before a deadlock is answered as an error.
DEADLOCK_ATTEMPTS = 5
MAX_HEADER_SHAPES = 256
"""Distinct response header shapes kept; more are computed per request."""
_JSON_CONTENT_TYPE = (b"content-type", b"application/json")


class NativeBody(NamedTuple):
    """What a native handler reads beyond Rust's prepared inputs: the body
    source, the raw request headers and the raw query string (credentials and
    the body of a body method) and the TCP peer, from which the rate limit
    resolves its client like the full pipeline does."""

    source: BodySource | None
    headers: list[tuple[bytes, bytes]]
    query: bytes
    client: tuple[str, int] | None
    # The caller Rust already authenticated: `sub`, string scopes, and verified claims.
    principal: tuple[str, list[str], dict[str, Any]] | None = None
    # Lower-cased header dict built directly from Rust's native header vector
    # when available, avoiding the intermediate list[tuple[bytes, bytes]].
    header_dict: dict[str, str] | None = None
    # Request handle used for lazy, single-header auth lookups without
    # materializing `header_dict`.
    header_request: core.PreparedRequest | None = None
    # The host a trusted proxy forwards, which authentication reads as ``Host``.
    forwarded_host: str | None = None


def _native_headers(native: NativeBody) -> dict[str, str]:
    if native.header_dict is not None:
        return native.header_dict
    return core.header_dict(native.headers)


def _auth_headers(native: NativeBody) -> Mapping[str, str]:
    """The headers authentication reads, with ``Host`` as forwarded."""
    headers: Mapping[str, str] = (
        _LazyHeaders(native.header_request)
        if native.header_dict is None and native.header_request is not None
        else _native_headers(native)
    )
    if native.forwarded_host is None:
        return headers
    # ChainMap is only read here; the first mapping holds the replacement.
    return ChainMap(
        {"host": native.forwarded_host}, cast("MutableMapping[str, str]", headers)
    )


class BodySource(Protocol):
    """Where a request body comes from; the transport supplies it."""

    async def read(self, limit: int) -> bytes:
        """The whole body, refusing anything above ``limit`` bytes."""
        ...


def docs_response(page: Page) -> Response:
    """Answer for a documentation page or vendored asset."""
    headers: list[tuple[bytes, bytes]] = [
        (b"content-type", page.content_type.encode()),
        (b"x-content-type-options", b"nosniff"),
    ]
    if page.content_type.startswith("text/html"):
        headers.append((b"content-security-policy", CSP.encode()))
    cache = b"public, max-age=86400" if page.cacheable else b"no-cache"
    headers.append((b"cache-control", cache))
    return Response(200, page.body, headers)


def origin_of(scope: Scope) -> str:
    """The request's ``Origin`` header, or an empty string. Repeated headers
    are joined as ``header_map`` joins them, so they match no single origin."""
    found = [value for name, value in scope.get("headers", ()) if name == b"origin"]
    return b", ".join(found).decode("latin-1")


def routed_path(scope: Scope) -> str:
    """The path as the router reads it: the raw target when the server gives one,
    else the decoded ``path``. Never raises: a target that is not ASCII equals no
    path a ``check_host=False`` action can have."""
    raw_path: bytes | None = scope.get("raw_path")
    if raw_path is None:
        return str(scope.get("path", ""))
    return raw_path.split(b"?", 1)[0].decode("latin-1")


def names_one_host(scope: Scope, headers: dict[str, str]) -> bool:
    """Whether the request names its host as Kiso requires before any policy:
    repeated ``Host`` headers read as one comma-joined value, and HTTP/1.1 needs
    the header."""
    host = headers.get("host")
    if host is None:
        return str(scope.get("http_version", "1.1")) != "1.1"
    return "," not in host


# (name, code, message, source, expected, got), as the Rust server core reports it.
type NativeDetail = tuple[str, str, str, str, str | None, str | None]
# (code, message, available media types, details) of a request Rust rejected.
type NativeInputError = tuple[str, str, str | None, list[NativeDetail]]


def native_detail(
    name: str,
    code: str,
    message: str,
    source: str,
    expected: str | None,
    got: str | None,
) -> ErrorDetail:
    """The problem Rust found in a path or query parameter, as Python's binding
    builds it for the same input."""
    return ErrorDetail(
        name, code, message, expected=expected, got=got, loc=(source, name)
    )


def _enter(trail: list[str] | None, stage: str) -> None:
    """Note that the guard ``stage`` is about to run, when a journal is open."""
    if trail is not None:
        trail.append(stage)


def _not_acceptable_error(accept: str, renderers: Sequence[Renderer]) -> HTTPError:
    """Build a 406 ``HTTPError`` naming the rejected ``Accept`` and available
    media types."""
    wanted = ", ".join(r.media_type for r in renderers)
    return HTTPError(
        HTTPStatus.NOT_ACCEPTABLE,
        "not_acceptable",
        message=not_acceptable_message(accept, wanted),
        available=wanted,
    )


def _resolve_renderer(
    route: Route, renderer: Renderer | None, value: object, accept: str
) -> Renderer | Redirect:
    """Return ``renderer`` if it can encode ``value``, otherwise re-negotiate
    across compatible renderers, apply ``on_not_acceptable``, or raise 406."""
    if renderer is not None and renderer.can_render(value):
        return renderer
    compatible = [r for r in route.renderers if r.can_render(value)]
    if not compatible and renderer is not None:
        return renderer
    chosen = negotiate(accept, compatible)
    if chosen is not None:
        return chosen
    if route.on_not_acceptable is not None:
        return route.on_not_acceptable
    raise _not_acceptable_error(accept, compatible)


def native_input_exception(error: NativeInputError) -> Exception:
    """Map Rust's bounded native input errors to the public pipeline errors."""
    code, message, available, details = error
    if code == "bad_path_encoding":
        mapped: Exception = HTTPError(HTTPStatus.BAD_REQUEST, code)
    elif code == "not_acceptable":
        wanted = available or "application/json"
        mapped = HTTPError(
            HTTPStatus.NOT_ACCEPTABLE,
            code,
            message=not_acceptable_message("", wanted),
            available=wanted,
        )
    elif code == "invalid_query":
        mapped = InvalidBody(code, message)
    elif code == "validation_error":
        mapped = ValidationError([native_detail(*item) for item in details])
    else:
        mapped = RuntimeError(message)
    return mapped


def _proxy_policy(
    settings: AppSettings | None, trusted: tuple[Any, ...]
) -> NativeProxyPolicy:
    """The trusted-proxy policy of the server settings, warning when a family
    is chosen that no peer may use."""
    server = settings.server if settings else None
    policy = build_proxy_policy(
        trusted,
        forwarded_host=bool(server and server.trust_forwarded_host),
        family=server.forwarded_headers if server else "x-forwarded",
    )
    if policy.reads_forwarded() and not trusted:
        log.warning(
            'server.forwarded_headers = "forwarded" has no effect without '
            "server.trusted_proxies: no peer may supply a Forwarded header"
        )
    if settings and policy.trusts_forwarded_host() and ANY in settings.allowed_hosts:
        log.warning(
            "server.trust_forwarded_host with allowed_hosts = '*' accepts any host "
            "a trusted proxy forwards; list the hosts in allowed_hosts"
        )
    return policy


def route_answer_of(route: Route, default: frozenset[bytes]) -> RouteAnswer | None:
    """A route's header opt-outs and ``Mount`` exclusion, ``None`` when it
    answers with the application's headers."""
    own = route.excluded_security_headers
    excluded = None if own is None else names_of(own)
    if excluded == default:
        excluded = None
    if route.security_headers and route.request_id and excluded is None:
        return None
    return RouteAnswer(route.security_headers, route.request_id, excluded)


def route_answers_of(
    bindings: Sequence[Binding], default: frozenset[bytes] = frozenset()
) -> tuple[list[RouteAnswer | None], bool]:
    """One per action: its header opt-outs, ``None`` when it has none; and
    whether any action has some."""
    answers = [route_answer_of(b.route, default) for b in bindings]
    return answers, any(a is not None for a in answers)


class Pipeline:
    """One pipeline per worker process; it owns that worker's runtime state."""

    def __init__(self, app: Hinoki) -> None:
        check_resolved()
        self.app = app
        self.bindings = app.bindings
        self.rate_limit_metrics: core.RateLimitMetrics | None = None
        self.websockets = app.websockets
        self.crud_plan_selections: list[Any] = []
        self.crud_plan_reasons: list[str] = []
        self.startup_url = app.startup_url
        self.document = self._document(app)
        self.docs = docs_pages(
            app.openapi_url, app.docs_url, app.redoc_url, app.docs_brand
        )
        self._add_llms(app)
        self.startup_response = (
            Response.json(HTTPStatus.OK, {"status": "ok"})
            if self.startup_url is not None
            else None
        )
        self._check_reserved_paths()
        self.ctx = ModuleContext(app.settings)
        self.events = app.events
        self.logging = (
            app.settings.logging if isinstance(app.settings, AppSettings) else None
        )
        self.debug = isinstance(app.settings, AppSettings) and app.settings.debug
        core.set_lossy_query_enabled(
            isinstance(app.settings, AppSettings) and app.settings.server.lossy_query
        )
        self.hosts = HostPolicy.of(
            app.settings, host_trusting=host_trusting_feature(app) is not None
        )
        # The paths of the ``check_host=False`` actions, all literal GET routes.
        self.host_exempt = frozenset(
            b.route.path for b in self.bindings if not b.route.check_host
        )
        self.cors = CorsPolicy.of(app.settings)
        self.route_cors = [
            None if b.route.cors is None else CorsPolicy.from_cors(b.route.cors)
            for b in self.bindings
        ]
        self.has_route_cors = any(policy is not None for policy in self.route_cors)
        # Plans of generated CRUD actions whose resource maps its errors, by
        # ``id(binding)``; bindings live as long as the pipeline.
        self.crud_errors = {
            id(binding): plan
            for binding in self.bindings
            if (plan := crud_error_plan(binding.route)) is not None
        }
        self.reminders = Reminders([b.route for b in self.bindings])
        settings = app.settings if isinstance(app.settings, AppSettings) else None
        self.security = settings.security if settings else SecuritySettings()
        self.trusted_origins = frozenset(
            map(normalized_origin, self.security.trusted_origins)
        )
        self.cookie_format = app.response_settings.cookie_format
        self._init_proxy_and_ids(settings)
        self._set_header_policy()
        self.has_early_checks = (
            self.hosts is not None
            or self.cors is not None
            or self.has_route_cors
            or self.security.redirect_https
            or self.startup_url is not None
            or self.document is not None
            or bool(self.docs)
        )
        self.executor = SyncExecutor(app.runtime.sync_workers, app.runtime.sync_queue)
        self._base_context: tuple[int, contextvars.Context] | None = None
        self._cached_services: (
            tuple[
                int,
                Database | None,
                Mailer | None,
                Cache | None,
                TracingModule | None,
            ]
            | None
        ) = None
        self.streams = Streams(app.runtime.max_streams)
        needs_database = any(b.route.atomic for b in self.bindings)
        required_resources = tuple(
            (param.resource_type, binding.route.name)
            for binding in self.bindings
            for param in binding.resource_params
            if param.resource_type is not None
        )
        self.session_websockets = frozenset(
            id(route) for route in self.websockets if websocket_needs_session(route)
        )
        session_routes = (
            *(binding.route.name for binding in self.bindings if binding.needs_session),
            *(
                route.name
                for route in self.websockets
                if id(route) in self.session_websockets
            ),
        )
        session_resources = tuple(
            (kind, name)
            for name in session_routes
            for kind in (SessionStore, SessionSettings)
        )
        self.lifespan = Lifespan(
            app.modules,
            self.ctx,
            self.executor,
            app.runtime,
            needs_database=needs_database,
            required_resources=(*required_resources, *session_resources),
            on_startup=app.on_startup,
            on_shutdown=(*app.on_shutdown, self._release_rate_limits),
            events=app.events,
        )

    def _init_proxy_and_ids(self, settings: AppSettings | None) -> None:
        self.trusted_proxies = tuple(
            ipaddress.ip_network(value, strict=False)
            for value in (settings.server.trusted_proxies if settings else ())
        )
        self.has_trusted_proxies = bool(self.trusted_proxies)
        self.proxy_policy = _proxy_policy(settings, self.trusted_proxies)
        # Set only while a proxy may name the host, so requests ask nothing else.
        self.host_proxies = (
            self.proxy_policy if self.proxy_policy.trusts_forwarded_host() else None
        )
        self.request_id_header = (
            settings.server.request_id_header.lower() if settings else "x-request-id"
        )
        self.trust_request_id = settings.server.trust_request_id if settings else False
        # Fixed for the worker's life: computed once, not for every request.
        self.request_id_name = self.request_id_header.encode("ascii")
        self.header_shapes: dict[
            object, tuple[tuple[tuple[bytes, bytes], ...], bool]
        ] = {}
        self.request_ids = itertools.count()
        self.request_id_prefix = secrets.token_hex(8)

    def _add_llms(self, app: Hinoki) -> None:
        """Render the llms.txt page once, at startup, from the OpenAPI document the
        worker already holds (or builds for it when the JSON is not served)."""
        if not app.llms_url:
            return
        if app.llms_url in self.docs:
            raise RegistrationError(
                f"{app.llms_url} is already used by the documentation viewer"
            )
        document = self.document if self.document is not None else app.openapi()
        text = render_llms(document, openapi_url=app.openapi_url)
        self.docs.update(llms_pages(app.llms_url, text))

    @staticmethod
    def _document(app: Hinoki) -> dict[str, Any] | None:
        """Build the OpenAPI document once, at startup, if it is served."""
        if app.openapi_url is None:
            return None
        if any(route.path == app.openapi_url for route in app.routes):
            raise RegistrationError(f"{app.openapi_url} is already used by a route")
        return app.openapi()

    def _check_reserved_paths(self) -> None:
        """Check startup and documentation paths for route collisions."""
        self._check_startup_url()
        for path in self.docs:
            if self.app.lookup("GET", path) is not None:
                raise RegistrationError(
                    f"{path} is served by the documentation viewer and also "
                    "matches a route; move one of them"
                )

    def _check_startup_url(self) -> None:
        """Keep the fixed probe out of application and documentation routes."""
        path = self.startup_url
        if path is None:
            return
        if path == self.app.openapi_url or path in self.docs:
            raise RegistrationError(
                f"{path} is already used by the documentation viewer"
            )
        if any(
            self.app.lookup(route.method, path) is not None for route in self.app.routes
        ):
            raise RegistrationError(f"{path} is already matched by a route")

    async def handle(
        self,
        scope: Scope,
        source: BodySource,
        rid: str | None = None,
        route: MatchedRoute | None = None,
    ) -> Response:
        """Answer one request. The returned response carries its final headers
        (policy, route, request id, CORS, content-length) and its full body; a
        transport only drops the body for HEAD and writes it out. A transport
        that already chose the request id passes it as ``rid``, and one that
        already matched the route passes ``route`` (the action number and the
        raw, still percent-encoded path parameters), so it is not looked up again."""
        return await self._answer(scope, source, rid, route, finish=True)

    async def handle_unfinished(
        self,
        scope: Scope,
        source: BodySource,
        rid: str,
        route: MatchedRoute | None = None,
        *,
        vetted: bool = False,
    ) -> Response:
        """``handle`` without the final headers, for a transport that adds them
        itself with the route headers this leaves in ``context.route_headers``
        (Kiso: ``PreparedRequest.respond_routed``). ``vetted`` is for a routed
        request whose transport already applied the readiness, size, host,
        preflight, HTTPS-redirect, probe and documentation policies of this
        pipeline (Kiso's ``ServerCore.classify``), so they are not repeated."""
        return await self._answer(scope, source, rid, route, vetted=vetted)

    async def _answer(
        self,
        scope: Scope,
        source: BodySource,
        rid: str | None,
        route: MatchedRoute | None,
        *,
        vetted: bool = False,
        finish: bool = False,
    ) -> Response:
        if self.has_trusted_proxies:
            scope, trusted = effective_scope(scope, self.proxy_policy)
        else:
            trusted = False
        if rid is None:
            rid = (
                self._request_id(scope, trusted)
                if trusted and self.trust_request_id
                else self._new_request_id()
            )
        work = self._respond(scope, source, rid, route, vetted=vetted)
        return await self._in_request_context(
            rid,
            work,
            finish_scope=scope if finish else None,
            trace_scope=scope,
        )

    async def handle_native(
        self,
        binding: Binding,
        rid: str,
        args: dict[str, object],
        input_error: NativeInputError | None,
        body: NativeBody | None = None,
        defer: bool = False,
        *,
        metadata: tuple[str, str, str | None, str] | None = None,
    ) -> Response:
        """Run an eligible handler with Rust-prepared path and query inputs;
        ``body`` supplies the request body and headers of a body method."""
        trace_headers = (
            _extract_trace_headers(body.headers) if body is not None else None
        )
        trace_meta = (metadata[0], metadata[1]) if metadata is not None else None
        return await self._in_request_context(
            rid,
            self._respond_native(binding, rid, args, input_error, body, defer),
            metadata=metadata,
            trace_headers=trace_headers,
            trace_meta=trace_meta,
        )

    async def handle_native_error(
        self,
        exc: Exception,
        rid: str,
        *,
        metadata: tuple[str, str, str | None, str] | None = None,
    ) -> Response:
        """Translate an error raised after a native handler returned (such as
        deferred JSON encoding) inside the request context."""
        return await self._in_request_context(
            rid, self.native_failure(exc, rid), metadata=metadata
        )

    async def handle_native_failure(
        self,
        action: int,
        rid: str,
        failure: core.NativeFailure,
        *,
        metadata: tuple[str, str, str | None, str] | None = None,
    ) -> Response:
        """Translate a Rust CRUD failure through the application's error path."""
        return await self._in_request_context(
            rid,
            self._respond_native_failure(action, rid, failure),
            metadata=metadata,
        )

    async def admit_websocket(
        self,
        rid: str,
        route: WebSocketRoute,
        scope: Scope,
        params: dict[str, str] | None,
    ) -> Admitted | Response:
        """Judge a WebSocket handshake as an HTTP action is judged: the caller,
        the subprotocol and the arguments. A refusal is the HTTP answer to send
        instead of the upgrade, with the same error mapping as any action.
        ``params`` is ``None`` for a path that is not valid percent-encoding."""
        headers, _ = core.request_headers(scope.get("headers", []))
        return await self._in_request_context(
            rid, self._admit_websocket(rid, route, scope, headers, params)
        )

    async def _admit_websocket(
        self,
        rid: str,
        route: WebSocketRoute,
        scope: Scope,
        headers: dict[str, str],
        params: dict[str, str] | None,
    ) -> Admitted | Response:
        try:
            if params is None:
                raise HTTPError(HTTPStatus.BAD_REQUEST, "bad_path_encoding")
            return await run_inline(
                self._admit_with_session(route, scope, headers, params),
                self.app.runtime.request_timeout,
            )
        except RequestDeadline as exc:
            return format_http_error(
                HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                self.app.errors.formatter,
                exc=exc,
            )
        except ExecutorSaturated:
            return HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER
            ).response
        except BaseException as exc:
            return await error_response(
                self._default_error(handler_error(exc)),
                rid,
                self.app.errors,
                self.debug,
            )

    async def _admit_with_session(
        self,
        route: WebSocketRoute,
        scope: Scope,
        headers: dict[str, str],
        params: dict[str, str],
    ) -> Admitted:
        """Give a session-authenticated handshake its session, read-only. The
        handshake's ``Origin`` was already checked against the route's and the
        CORS policy's origins, which is what keeps another site's page from
        opening it with the visitor's cookie."""
        session = (
            await self._request_session(headers)
            if id(route) in self.session_websockets
            else None
        )
        return await admit_handshake(
            route,
            headers,
            scope.get("query_string", b""),
            params,
            session=session,
        )

    async def run_websocket(
        self,
        rid: str,
        route: WebSocketRoute,
        transport: Transport,
        admitted: Admitted,
        path: str,
    ) -> None:
        """Run the handler of an accepted connection in the request context."""
        await self._in_request_context(
            rid, run_session(route, transport, admitted, path)
        )

    async def handle_native_rows(
        self,
        action: int,
        rid: str,
        fallback: core.NativeRows,
        *,
        metadata: tuple[str, str, str | None, str] | None = None,
    ) -> Response:
        """Hydrate a Rust-fetched row in Python without issuing another query."""
        return await self._in_request_context(
            rid, self._respond_native_rows(action, rid, fallback), metadata=metadata
        )

    async def _respond_native_failure(
        self, action: int, rid: str, failure: core.NativeFailure
    ) -> Response:
        if failure[0] == "timeout":
            return format_http_error(
                HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                self.app.errors.formatter,
            )
        try:
            async with asyncio.timeout(self.app.runtime.request_timeout) as limit:
                try:
                    exception = self._default_error(
                        self._crud_error(
                            self.bindings[action],
                            self._native_failure_exception(action, failure),
                        )
                    )
                except Exception as exc:
                    exception = exc
                return await self._native_error_response(exception, rid)
        except TimeoutError as exc:
            if limit.expired():
                return format_http_error(
                    HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                    self.app.errors.formatter,
                    exc=exc,
                )
            return await self._native_error_response(exc, rid)

    async def _native_error_response(self, error: Exception, rid: str) -> Response:
        return await error_response(error, rid, self.app.errors, self.debug)

    async def _respond_native_rows(
        self, action: int, rid: str, fallback: core.NativeRows
    ) -> Response:
        try:
            async with asyncio.timeout(self.app.runtime.request_timeout) as limit:
                try:
                    result = await self._hydrate_native_rows(action, fallback)
                    binding = self.bindings[action]
                    result = shape_result(binding, result)
                    body = core.encode_json(result, None, False, None)
                    return Response.rendered(
                        binding.route.status, body, "application/json", False
                    )
                except Exception as exc:
                    return await error_response(
                        self._crud_error(self.bindings[action], exc),
                        rid,
                        self.app.errors,
                        self.debug,
                    )
        except TimeoutError as exc:
            if limit.expired():
                return format_http_error(
                    HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                    self.app.errors.formatter,
                    exc=exc,
                )
            return await error_response(exc, rid, self.app.errors, self.debug)

    async def _read_stored_rows(self, selection: Any, rows: Any) -> list[Any]:
        """The read schema of each stored row. A failure is a server fault: the
        log names the model, the schema, the fields and codes, never a value."""
        try:
            models = await selection.model.all()._hydrate(rows)
            return [
                selection.resource.read(
                    **{
                        name: getattr(model, name)
                        for name in selection.resource.read.specs()
                    }
                )
                for model in models
            ]
        except ValidationError as error:
            problems = ", ".join(f"{d.path} ({d.code})" for d in error.details)
            raise RuntimeError(
                f"a stored {selection.model.__name__} row does not satisfy "
                f"{selection.resource.read.__name__}: {problems}"
            ) from None
        except FieldError as error:
            # Names the model and column, never the stored value.
            raise RuntimeError(f"a stored row could not be hydrated: {error}") from None
        except (TypeError, ValueError) as error:
            # Their messages can echo the stored value: name the type only.
            raise RuntimeError(
                f"a stored row could not be hydrated ({type(error).__name__})"
            ) from None

    async def _hydrate_native_rows(
        self, action: int, fallback: core.NativeRows
    ) -> object:
        selection = self.crud_plan_selections[action]
        if selection is None:
            raise RuntimeError("native rows fallback has no CRUD plan")
        if selection.action not in {"list", "retrieve"}:
            raise RuntimeError("native rows fallback supports read actions only")
        rows, page_info = fallback
        items = await self._read_stored_rows(selection, rows)
        if selection.action == "list":
            if page_info is None:
                raise RuntimeError("native list fallback is missing page metadata")
            return ResultPage(items, *page_info)
        if not items:
            raise cast(
                Exception,
                selection.model.NotFound(f"{selection.model.__name__} not found"),
            )
        if len(items) != 1:
            raise RuntimeError("native item fallback must contain exactly one row")
        return items[0]

    def _native_failure_exception(
        self, action: int, failure: core.NativeFailure
    ) -> Exception:
        kind, message, constraint, table, sqlstate = failure
        if kind == "not_found":
            selection = self.crud_plan_selections[action]
            if selection is None:
                raise RuntimeError("native failure has no CRUD plan")
            return cast(Exception, selection.model.NotFound(message))
        exception_type: type[Exception] = {
            "unique": core.UniqueViolation,
            "foreign_key": core.ForeignKeyViolation,
            "not_null": core.NotNullViolation,
            "check": core.CheckViolation,
            "database": core.DatabaseError,
        }.get(kind, RuntimeError)
        exception = exception_type(message)
        if isinstance(exception, core.DatabaseError):
            exception.constraint = constraint
            exception.table = table
            exception.sqlstate = sqlstate
        return exception

    def _services(
        self,
    ) -> tuple[Database | None, Mailer | None, Cache | None, TracingModule | None]:
        version = self.ctx._version
        cached = self._cached_services
        if cached is not None and cached[0] == version:
            return cached[1], cached[2], cached[3], cached[4]
        db = self.ctx.find(Database)
        mailer = self.ctx.find(Mailer)
        cache = self.ctx.find(Cache)
        tracing = self.ctx.find(TracingModule)
        self._cached_services = (version, db, mailer, cache, tracing)
        return db, mailer, cache, tracing

    def _enter_trace(
        self,
        tracing: TracingModule | None,
        recorder: Callable[[Span], None] | None,
        nested: bool,
        trace_headers: tuple[str | None, str | None] | None,
        trace_meta: tuple[str, str] | None,
        trace_scope: Scope | None,
    ) -> tuple[
        TraceContext | None,
        contextvars.Token[TraceContext | None] | None,
        contextvars.Token[Any] | None,
        int,
        tuple[str, str] | None,
    ]:
        recorder_token = (
            context.span_recorder.set(tracing.record) if tracing is not None else None
        )
        if recorder is None:
            trace_token = context.trace_context.set(None) if nested else None
            return None, trace_token, recorder_token, 0, trace_meta
        if trace_headers is None and trace_scope is not None:
            trace_headers = _extract_trace_headers(trace_scope.get("headers", ()))
        if trace_meta is None and trace_scope is not None:
            trace_meta = (trace_scope.get("method", ""), trace_scope.get("path", ""))
        active_trace = _resolve_request_trace(trace_headers)
        trace_token = context.trace_context.set(active_trace)
        return (
            active_trace,
            trace_token,
            recorder_token,
            time.monotonic_ns(),
            trace_meta,
        )

    def _set_route_vars(
        self, nested: bool
    ) -> tuple[
        contextvars.Token[Any] | None,
        contextvars.Token[Any] | None,
        contextvars.Token[Any] | None,
        contextvars.Token[Any] | None,
    ]:
        return (
            context.route_headers.set(()) if self.has_route_headers or nested else None,
            context.rate_limit_headers.set(())
            if self.has_rate_limits or nested
            else None,
            context.route_cors.set(None) if self.has_route_cors or nested else None,
            context.route_answer.set(None) if self.has_answers or nested else None,
        )

    def _compute_default_json_shape(
        self, https: bool
    ) -> tuple[tuple[bytes, bytes], ...]:
        headers, _ = core.response_headers(
            [_JSON_CONTENT_TYPE],
            self.policy[https],
            (),
            self.request_id_name,
            b"",
            ALLOW_ORIGIN,
        )
        return tuple(headers[:-1])

    def _enter_request_vars(
        self,
        rid: str,
        nested: bool,
        metadata: tuple[str, str, str | None, str] | None,
        db: Database | None,
        mailer: Mailer | None,
        cache: Cache | None,
    ) -> tuple[
        contextvars.Token[str | None],
        contextvars.Token[Any] | None,
        tuple[
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
        ]
        | None,
        contextvars.Token[Any],
        contextvars.Token[Any],
        contextvars.Token[Database | None] | None,
        contextvars.Token[Mailer | None] | None,
        contextvars.Token[Cache | None] | None,
    ]:
        token = request_id.set(rid)
        meta_token = (
            context.request_meta.set(metadata or ("", "", None, ""))
            if metadata is not None or self.app.errors.formatter is not None
            else None
        )
        route_tokens = (
            self._set_route_vars(nested) if self.has_any_route_vars or nested else None
        )
        runner_token = context.sync_runner.set(self.executor.run)
        events_token = events_var.set(self.events)
        db_token = database_var.set(db) if db is not None or nested else None
        mailer_token = mailer_var.set(mailer) if mailer is not None or nested else None
        cache_token = cache_var.set(cache) if cache is not None or nested else None
        return (
            token,
            meta_token,
            route_tokens,
            runner_token,
            events_token,
            db_token,
            mailer_token,
            cache_token,
        )

    async def _in_request_context[T](
        self,
        rid: str,
        response: Awaitable[T],
        *,
        finish_scope: Scope | None = None,
        metadata: tuple[str, str, str | None, str] | None = None,
        trace_headers: tuple[str | None, str | None] | None = None,
        trace_meta: tuple[str, str] | None = None,
        trace_scope: Scope | None = None,
    ) -> T:
        db, mailer, cache, tracing = self._services()
        nested = finish_scope is not None and request_id.get() is not None
        recorder = (
            tracing.record if tracing is not None else context.span_recorder.get()
        )
        if recorder is not None or nested:
            active_trace, trace_token, recorder_token, start_ns, trace_meta = (
                self._enter_trace(
                    tracing, recorder, nested, trace_headers, trace_meta, trace_scope
                )
            )
        else:
            active_trace = None
            trace_token = None
            recorder_token = None
            start_ns = 0
        req_tokens = self._enter_request_vars(rid, nested, metadata, db, mailer, cache)
        status_code = 500
        try:
            result = await response
            if isinstance(result, Response):
                status_code = result.status
            if finish_scope is not None:
                return cast(
                    "T", self.with_headers(cast("Response", result), finish_scope, rid)
                )
            return result
        finally:
            if start_ns and active_trace is not None:
                _record_server_span(
                    active_trace, start_ns, rid, status_code, trace_meta
                )
            _reset_context_tokens(req_tokens, nested, trace_token, recorder_token)

    async def _respond_native(
        self,
        binding: Binding,
        rid: str,
        args: dict[str, object],
        input_error: NativeInputError | None,
        body: NativeBody | None = None,
        defer: bool = False,
    ) -> Response:
        response: Response
        try:
            async with asyncio.timeout(self.app.runtime.request_timeout) as limit:
                args = await self._native_arguments(binding, args, input_error, body)
                if defer and not binding.route.atomic:
                    response = await self._call_native(binding, args, body, defer=True)
                else:
                    response = await self._call_native(binding, args, body)
        except TimeoutError as exc:
            if limit.expired():
                response = format_http_error(
                    HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                    self.app.errors.formatter,
                    exc=exc,
                )
            else:
                response = await error_response(exc, rid, self.app.errors, self.debug)
        except BaseException as exc:
            response = await self.native_failure(handler_error(exc), rid)
        return response

    def native_failure_now(self, exc: Exception, rid: str) -> Response | None:
        """``native_failure`` without a coroutine; ``None`` when an application
        error handler may need to await. Run it in the request's context."""
        if isinstance(exc, ExecutorSaturated):
            return format_http_error(
                HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER),
                self.app.errors.formatter,
                exc=exc,
            )
        return error_response_now(exc, rid, self.app.errors, self.debug)

    def crud_failure_now(
        self,
        action: int,
        rid: str,
        failure: core.NativeFailure,
        *,
        metadata: tuple[str, str, str | None, str] | None = None,
    ) -> Response | None:
        """The answer for a Rust CRUD failure that needs no coroutine, or
        ``None`` to translate it with ``handle_native_failure``."""
        ctx = self.native_context(rid)
        if metadata is not None:
            ctx.run(context.request_meta.set, metadata)
        return ctx.run(self._crud_failure_now, action, rid, failure)

    def _crud_failure_now(
        self, action: int, rid: str, failure: core.NativeFailure
    ) -> Response | None:
        if failure[0] == "timeout":
            return format_http_error(
                HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                self.app.errors.formatter,
            )
        try:
            exception = self._default_error(
                self._crud_error(
                    self.bindings[action],
                    self._native_failure_exception(action, failure),
                )
            )
        except Exception as exc:
            exception = exc
        return error_response_now(exception, rid, self.app.errors, self.debug)

    async def native_failure(self, exc: Exception, rid: str) -> Response:
        """The answer for an error a native handler raised."""
        if isinstance(exc, ExecutorSaturated):
            return format_http_error(
                HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER),
                self.app.errors.formatter,
                exc=exc,
            )
        return await error_response(exc, rid, self.app.errors, self.debug)

    def has_tracing(self) -> bool:
        """Whether a ``TracingModule`` is active or configured on the app."""
        return self.ctx.find(TracingModule) is not None or any(
            isinstance(module, TracingModule) for module in self.app.modules
        )

    def _ensure_base_context(self) -> contextvars.Context:
        version = self.ctx._version
        cached = self._base_context
        if cached is not None and cached[0] == version:
            return cached[1]
        base = contextvars.Context()
        base.run(self._set_static_context)
        self._base_context = (version, base)
        return base

    def native_context(self, rid: str) -> contextvars.Context:
        """A fresh context holding what ``_in_request_context`` sets, for a
        handler Rust drives outside any task."""
        ctx = self._ensure_base_context().copy()
        ctx.run(request_id.set, rid)
        return ctx

    def native_metadata(
        self, request: core.PreparedRequest
    ) -> tuple[str, str, str | None, str] | None:
        if self.app.errors.formatter is None:
            return None
        action = request.action
        route = None if action is None else self.bindings[action].route.path
        return (
            request.method,
            unquote(request.path),
            route,
            request.query.decode("latin-1"),
        )

    def _set_static_context(self) -> None:
        db, mailer, cache, _ = self._services()
        context.route_headers.set(())
        context.rate_limit_headers.set(())
        context.route_cors.set(None)
        if self.has_answers:
            context.route_answer.set(None)
        context.sync_runner.set(self.executor.run)
        database_var.set(db)
        events_var.set(self.events)
        mailer_var.set(mailer)
        cache_var.set(cache)

    async def drive_native(
        self,
        binding: Binding,
        args: dict[str, object],
        native: NativeBody | None = None,
    ) -> Response:
        """The coroutine Rust drives for a native route: first, for a guarded
        route or a body method, the admission of the caller and the request
        values (``native`` carries the headers, the peer and the body), then
        the handler call and its encoding, inside the transaction of an
        ``atomic`` route, with no timeout and no error translation (the driver
        owns the deadline and the caller the errors). A guard that awaits
        something only asyncio can run hands the coroutine over like a handler
        does."""
        if native is not None:
            args = await self._native_arguments(binding, args, None, native)
        return await self._call_native(
            binding, args, native, defer=not binding.route.atomic
        )

    async def native_continue(
        self,
        rid: str,
        work: Awaitable[Response],
        timeout: float | None,
        reason: str | None = None,
    ) -> Response:
        """Finish a driven handler that awaited something only asyncio can
        run, under what is left of the request timeout. A handler already
        cancelled (``reason``) only unwinds: its cleanup is not cancelled again,
        and a deadline that ends it is the ``504``."""
        if reason is not None:
            return await self._unwind(rid, work, reason)
        response: Response
        try:
            async with asyncio.timeout(timeout) as limit:
                response = await work
        except TimeoutError as exc:
            if limit.expired():
                response = format_http_error(
                    HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                    self.app.errors.formatter,
                    exc=exc,
                )
            else:
                response = await error_response(exc, rid, self.app.errors, self.debug)
        except BaseException as exc:
            response = await self.native_failure(handler_error(exc), rid)
        return response

    async def _unwind(
        self, rid: str, work: Awaitable[Response], reason: str
    ) -> Response:
        try:
            token = unwinding.set(True)
            try:
                return await work
            finally:
                unwinding.reset(token)
        # Only our own deadline is absorbed, any other cancellation is re-raised.
        except asyncio.CancelledError:  # NOSONAR
            task = asyncio.current_task()
            if reason == "deadline" and task is not None and task.cancelling() == 0:
                return format_http_error(
                    HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                    self.app.errors.formatter,
                )
            raise
        except BaseException as exc:
            return await self.native_failure(handler_error(exc), rid)

    def _request_id(self, scope: Scope, trusted: bool) -> str:
        """The trusted inbound request id when configured and valid, else a new
        one."""
        incoming = None
        if trusted and self.trust_request_id:
            incoming, saw_header = inbound_request_id_checked(
                scope.get("headers", ()), self.request_id_name
            )
            if incoming is None and saw_header:
                log.warning("ignored invalid request ID from trusted proxy")
        return incoming or self._new_request_id()

    def new_request_id(self) -> str:
        """A fresh request id, for a connection that has no HTTP request to
        take one from."""
        return self._new_request_id()

    def _new_request_id(self) -> str:
        """32 hex characters, unique within the process (random per-worker
        prefix and a counter), without a system call per request."""
        return f"{self.request_id_prefix}{next(self.request_ids):016x}"

    def shaped_headers(
        self,
        response: Response,
        https: bool,
        keeps_policy: bool = True,
        excluded: frozenset[bytes] | None = None,
        *,
        host_refusal: bool = False,
    ) -> tuple[tuple[tuple[bytes, bytes], ...], bool]:
        """The final headers but the request id, and whether the answer set its
        own ``allow_origin``. Fixed by the answer's own headers, the policy and
        the route's headers, so each distinct shape is computed once; a shape
        beyond the bound (headers that carry per-request values) is not kept.
        ``keeps_policy`` and ``excluded`` are the route's opt-out and ``Mount``
        exclusion."""
        route_headers = context.route_headers.get() if self.has_route_headers else ()
        # The headers the policy leaves out are part of the key: a shape kept
        # for one answer must not serve one with another policy.
        key: object
        if self.scoped or not keeps_policy or excluded is not None:
            dropped = self.scopes.dropped(
                keeps_policy, excluded, response.status, host_refusal=host_refusal
            )
            policy = self.scopes.headers(https, dropped)
            key = (https, dropped, route_headers, tuple(response.headers))
        else:
            policy = self.policy[https]
            key = (https, route_headers, tuple(response.headers))
        try:
            shape = self.header_shapes.get(key)
        except TypeError:  # an unhashable header entry
            key, shape = None, None
        if shape is None:
            headers, has_allow_origin = core.response_headers(
                response.headers,
                policy,
                route_headers,
                self.request_id_name,
                b"",
                ALLOW_ORIGIN,
            )
            shape = (tuple(headers[:-1]), has_allow_origin)
            if key is not None and len(self.header_shapes) < MAX_HEADER_SHAPES:
                self.header_shapes[key] = shape
        return shape

    def _set_header_policy(self) -> None:
        """The security header policies of the answers, fixed for the worker."""
        self.has_route_headers = any(b.owner_headers for b in self.bindings)
        self.has_rate_limits = any(
            b.route.rate_limit is not None for b in self.bindings
        )
        self.scopes = HeaderScopes(self.security)
        self.policy = {
            secure: self.scopes.headers(secure, self.scopes.dropped(True, None, None))
            for secure in (True, False)
        }
        self.bare_policy = {
            secure: self.scopes.headers(secure, self.scopes.dropped(False, None, None))
            for secure in (True, False)
        }
        # Without any opt-out the answer context is never set or read.
        self.route_answers, has_route_answers = route_answers_of(
            self.bindings, self.scopes.default
        )
        self.has_answers = has_route_answers or self.scopes.host_refusal is not None
        # Whether an answer's headers depend on more than its scheme.
        self.scoped = (
            self.has_answers
            or bool(self.scopes.statuses)
            or self.scopes.host_refusal is not None
        )
        self.has_any_route_vars = (
            self.has_route_headers
            or self.has_rate_limits
            or self.has_route_cors
            or self.has_answers
        )
        shapes: list[tuple[tuple[bytes, bytes], ...] | None] | None = (
            [None, None] if not self.scoped and not self.has_route_headers else None
        )
        self.default_json_shapes = shapes

    def answer_for(self, action: int | None) -> RouteAnswer | None:
        """The header opt-outs of an action, ``None`` when it has none."""
        return None if action is None else self.route_answers[action]

    def _append_response_tail(
        self,
        headers: list[tuple[bytes, bytes]],
        response: Response,
        scope: Scope,
        has_allow_origin: bool,
    ) -> None:
        if self.has_rate_limits:
            extra = context.rate_limit_headers.get()
            if extra:
                headers.extend((name.encode(), value.encode()) for name, value in extra)
        policy = (
            context.route_cors.get() if self.has_route_cors else None
        ) or self.cors
        if policy is not None and not has_allow_origin:
            # An answer that sets its own CORS headers keeps them.
            headers.extend(policy.headers_from_scope(scope.get("headers", ())))
        stream = response.stream
        if stream is not None:
            length = declared_length(stream)
            if length is not None:
                headers.append((b"content-length", str(length).encode()))
        elif response.status not in BODYLESS:
            headers.append((b"content-length", str(len(response.body)).encode()))

    def _default_json_shape(
        self, shapes: list[tuple[tuple[bytes, bytes], ...] | None], https: bool
    ) -> tuple[tuple[bytes, bytes], ...]:
        idx = 1 if https else 0
        cached = shapes[idx]
        if cached is None:
            cached = self._compute_default_json_shape(https)
            shapes[idx] = cached
        return cached

    def with_headers(self, response: Response, scope: Scope, rid: str) -> Response:
        """Replace the answer's headers with the final ones."""
        if (
            self.default_json_shapes is not None
            and len(response.headers) == 1
            and response.headers[0] == _JSON_CONTENT_TYPE
        ):
            shaped = self._default_json_shape(
                self.default_json_shapes, scope.get("scheme", "") == "https"
            )
            has_allow_origin = False
            headers = [*shaped, (self.request_id_name, rid.encode("ascii"))]
        else:
            answer = context.route_answer.get() if self.has_answers else None
            shaped, has_allow_origin = self.shaped_headers(
                response,
                scope.get("scheme", "") == "https",
                answer is None or answer.security_headers,
                None if answer is None else answer.excluded,
                host_refusal=bool(answer and answer.host_refusal),
            )
            if answer is None or answer.request_id:
                headers = [*shaped, (self.request_id_name, rid.encode("ascii"))]
            else:
                headers = list(shaped)
        self._append_response_tail(headers, response, scope, has_allow_origin)
        # A new object: the answer may belong to a reused exception instance.
        return Response(response.status, response.body, headers, response.stream)

    async def _respond(
        self,
        scope: Scope,
        source: BodySource,
        rid: str,
        route: MatchedRoute | None,
        *,
        vetted: bool = False,
    ) -> Response:
        try:
            return await run_inline(
                self._serve(scope, source, route, vetted=vetted),
                self.app.runtime.request_timeout,
            )
        except RequestDeadline as exc:
            return format_http_error(
                HTTPError(HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
                self.app.errors.formatter,
                exc=exc,
            )
        except ExecutorSaturated as exc:  # a plain-def hook found the pool full
            return format_http_error(
                HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER),
                self.app.errors.formatter,
                exc=exc,
            )
        except BaseException as exc:
            return await error_response(
                self._default_error(handler_error(exc)),
                rid,
                self.app.errors,
                self.debug,
            )

    def _bound(
        self,
        scope: Scope,
        binding: Binding,
        path_params: dict[str, str],
        headers: dict[str, str],
        raw_body: bytes,
        principal: Caller[Any] | None,
        query: dict[str, list[str]] | None,
    ) -> tuple[Request | None, dict[str, object]]:
        """The request object and the handler arguments; a binding failure
        answers as the route's ``input_errors`` say."""
        try:
            request: Request | None = None
            if binding.needs_request:
                request, data = build_request(
                    scope, binding, path_params, headers, raw_body, principal, query
                )
            else:
                data = plain_data(scope, path_params, principal, query)
            return request, self._defer_errors(binding, binding.collect(data))
        except ValidationError as exc:
            mapped = self._input_error(binding, exc)
            if mapped is exc:
                raise
            raise mapped from exc

    def _defer_errors(
        self, binding: Binding, args: dict[str, object]
    ) -> dict[str, object]:
        """``args``, with each ``Deferred`` body answering its problems as the
        route's ``input_errors`` say."""
        for param in binding.params:
            if param.deferred:
                cast("Deferred[Any]", args[param.name]).translate_with(
                    lambda exc: self._input_error(binding, exc, deferred=True)
                )
        return args

    def _input_error(
        self, binding: Binding, error: ValidationError, *, deferred: bool = False
    ) -> Exception:
        """The answer of a binding failure: a generated CRUD action's mapping
        first, then the route's ``input_errors``, else ``error`` itself."""
        if binding.route.input_errors is None:
            return error
        mapped = self._crud_error(binding, error)
        return (
            mapped
            if mapped is not error
            else input_answer(binding, error, deferred=deferred)
        )

    def _db_error(self, binding: Binding, error: Exception) -> Exception:
        """The route's declarative ``db_errors`` mapping, else ``error``."""
        mapping = binding.route.db_errors
        if mapping is None:
            return error
        translated = mapping.translate(error)
        return error if translated is None else translated

    def _crud_error(self, binding: Binding, error: Exception) -> Exception:
        """The mapped answer of a generated CRUD action's resource, or the
        route's ``db_errors``, else ``error``."""
        plan = self.crud_errors.get(id(binding))
        if plan is not None:
            mapped = plan.translate(error)
            if mapped is not error:
                return mapped
        return self._db_error(binding, error)

    def _default_error(self, error: Exception) -> Exception:
        if (
            isinstance(error, core.UniqueViolation)
            and self.app.errors.find(error) is None
        ):
            return Conflict()
        return error

    def _set_request_meta(
        self, scope: Scope, route: str | None
    ) -> tuple[str, str, str]:
        raw_query = scope.get("query_string", b"")
        query_str = raw_query.decode("latin-1") if isinstance(raw_query, bytes) else ""
        req_method = str(scope.get("method", ""))
        req_path = str(scope.get("path", ""))
        context.request_meta.set((req_method, req_path, route, query_str))
        return req_method, req_path, query_str

    def _run_early_response(
        self, scope: Scope, headers: dict[str, str]
    ) -> Response | None:
        try:
            return self._early_response(scope, headers)
        except HTTPError as exc:
            journal.note_refusal("policy", exc)
            raise

    def _check_early(
        self, scope: Scope, headers: dict[str, str], header_total: int
    ) -> Response | None:
        self._check_request_sizes(scope, header_total)
        if self.has_trusted_proxies and forwarded_refused(scope):
            raise HTTPError(HTTPStatus.BAD_REQUEST, "bad_forwarded")
        if self.has_early_checks:
            return self._run_early_response(scope, headers)
        return None

    async def _serve(
        self,
        scope: Scope,
        source: BodySource,
        route: MatchedRoute | None,
        *,
        vetted: bool = False,
    ) -> Response:
        """Ready check, host and preflight policies, routing, authentication,
        then (only if the action takes a body) reading and validating it, then
        the handler. A ``vetted`` routed request skips the policies its
        transport already applied."""
        if not self.lifespan.ready:
            raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "not_ready", RETRY_LATER)
        track_meta = self.app.errors.formatter is not None
        meta_parts = self._set_request_meta(scope, None) if track_meta else None
        headers, header_total = core.request_headers(scope.get("headers", []))
        if (
            context.trace_context.get() is None
            and (tp := headers.get("traceparent")) is not None
        ):
            context.trace_context.set(
                TraceContext.from_headers(tp, headers.get("tracestate"))
            )
        if not (vetted and route is not None):
            early = self._check_early(scope, headers, header_total)
            if early is not None:
                return early
        binding, path_params = self._resolve_request(scope, route)
        if meta_parts is not None:
            context.request_meta.set(
                (meta_parts[0], meta_parts[1], binding.route.path, meta_parts[2])
            )
        if binding.route.middleware:
            return await self._through_middleware(
                scope, source, binding, path_params, headers
            )
        return await self._dispatch_request(
            scope, source, binding, path_params, headers
        )

    async def _through_middleware(
        self,
        scope: Scope,
        source: BodySource,
        binding: Binding,
        path_params: dict[str, str],
        headers: dict[str, str],
    ) -> Response:
        """Run the action's middleware around the rest of the request. The
        innermost step translates an error into its answer, so a middleware
        always receives a ``Response`` and the action's transaction is already
        rolled back; one that raises is translated by the caller."""
        rid = request_id.get() or ""
        head = MiddlewareRequest(
            method=scope["method"],
            path=scope["path"],
            route=binding.route.path,
            headers=MappingProxyType(headers),
            query=scope.get("query_string", b"").decode("latin-1"),
            client=scope.get("client"),
            scheme=scope.get("scheme", ""),
            request_id=rid,
        )
        chain = binding.route.middleware
        produced: list[StreamHandle] = []

        async def action() -> HandlerResponse:
            try:
                response = await self._dispatch_request(
                    scope, source, binding, path_params, headers
                )
            except BaseException as exc:
                response = await self._translated(handler_error(exc), rid)
            if response.stream is not None:
                produced.append(response.stream)
                return response.stream.answer
            return HandlerResponse.raw(response.status, response.body, response.headers)

        async def call(index: int) -> HandlerResponse:
            if index == len(chain):
                return await action()
            called = False

            async def call_next() -> HandlerResponse:
                nonlocal called
                if called:
                    raise RuntimeError("call_next() was already called")
                called = True
                return await call(index + 1)

            answer = await chain[index](head, call_next)
            if not isinstance(answer, HandlerResponse):
                raise TypeError(
                    f"middleware {type(chain[index]).__name__} must return a "
                    f"Response, got {type(answer).__name__}"
                )
            return answer

        try:
            final = await call(0)
        except BaseException:
            await self._drop(produced)
            raise
        return await self._settle(final, produced)

    async def _drop(self, produced: list[StreamHandle]) -> None:
        """Close the streams a middleware chain left unsent."""
        for handle in produced:
            await discard(handle, self.executor)
        produced.clear()

    async def _settle(
        self, final: HandlerResponse, produced: list[StreamHandle]
    ) -> Response:
        """The answer after the middleware chain: the handler's stream when the
        chain kept its body (a header added, for instance), a new stream the
        chain built, or a complete response (the handler's stream is then
        closed without being sent)."""
        if not isinstance(final, Streamed):
            await self._drop(produced)
            return Response(
                final.status, final.body, list(final.headers_in(self.cookie_format))
            )
        if produced and produced[0].answer.same_body(final):
            handle = produced[0]
            handle.answer = final
            return Response(
                final.status,
                b"",
                list(final.headers_in(self.cookie_format)),
                handle,
            )
        await self._drop(produced)
        return await self._new_stream(final)

    async def _new_stream(self, answer: Streamed) -> Response:
        """A stream that a middleware created, with its own place."""
        lease = self.streams.lease()
        if lease is None:
            await discard_answer(answer, self.executor)
            raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER)
        try:
            response = await self._stream_response(answer)
        except BaseException:
            lease.release()
            raise
        if response.stream is not None:
            response.stream.lease = lease
        return response

    async def _translated(self, exc: Exception, rid: str) -> Response:
        """The answer for an error raised while serving a request."""
        if isinstance(exc, ExecutorSaturated):
            return format_http_error(
                HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER),
                self.app.errors.formatter,
                exc=exc,
            )
        return await error_response(
            self._default_error(exc), rid, self.app.errors, self.debug
        )

    def _early_response(  # noqa: PLR0911 - direct response per early policy
        self, scope: Scope, headers: dict[str, str]
    ) -> Response | None:
        """Apply request policies and serve generated documentation early."""
        refusal = self._policy_response(scope, headers)
        if refusal is not None:
            return refusal
        startup = self._startup_response(scope, headers)
        if startup is not None:
            return startup
        if self.document is not None and self._is_document_request(scope):
            return Response.json(HTTPStatus.OK, self.document)
        page = (
            self.docs.get(scope["path"]) if scope["method"] in {"GET", "HEAD"} else None
        )
        if page is not None:
            return docs_response(page)
        return None

    def _startup_response(
        self, scope: Scope, headers: dict[str, str]
    ) -> Response | None:
        """Respond to the configured startup probe without resolving a route."""
        path = self.startup_url
        if path is None:
            return None
        raw_path = scope.get("raw_path")
        if raw_path is None:
            if scope.get("path") != path:
                return None
        elif raw_path != path.encode("ascii"):
            return None
        method = scope["method"]
        if method not in {"GET", "HEAD"}:
            raise HTTPError(
                HTTPStatus.METHOD_NOT_ALLOWED,
                "method_not_allowed",
                [(b"allow", b"GET, HEAD")],
            )
        if negotiate(headers.get("accept", ""), (JSONRenderer(),)) is None:
            raise HTTPError(
                HTTPStatus.NOT_ACCEPTABLE,
                "not_acceptable",
                available="application/json",
            )
        parse_query(scope.get("query_string", b""))
        if self.startup_response is None:
            raise RuntimeError("startup response was not initialized")
        return self.startup_response

    def _resolve_request(
        self, scope: Scope, route: MatchedRoute | None
    ) -> tuple[Binding, dict[str, str]]:
        """Match a route (unless the transport did) and establish its
        response-header context."""
        if route is None:
            action, path_params = self._route(scope)
        else:
            if route[1] is None:
                raise HTTPError(HTTPStatus.BAD_REQUEST, "bad_path_encoding")
            action, path_params = route[0], route[1]
        binding = self.bindings[action]
        if self.has_route_headers:
            context.route_headers.set(binding.owner_headers)
        if self.has_route_cors:
            context.route_cors.set(self.route_cors[action])
        if self.has_answers:
            context.route_answer.set(self.route_answers[action])
        self.reminders.called(binding.route)
        return binding, path_params

    async def _dispatch_request(
        self,
        scope: Scope,
        source: BodySource,
        binding: Binding,
        path_params: dict[str, str],
        headers: dict[str, str],
    ) -> Response:
        """Authorize, negotiate, read only required bodies, and invoke."""
        admitted = await self._admit(scope, binding, headers)
        renderer = admitted[3]
        if renderer is None:
            action = binding.route.on_not_acceptable
            if isinstance(action, Redirect) or (
                isinstance(action, RedirectRenderer) and action.is_static
            ):
                return self._redirect_response(action, None, None, vary=True)
        raw_body = (
            await self._body(source, headers.get("content-length", ""))
            if binding.route.method in BODY_METHODS
            else b""
        )
        if binding.route.idempotent is None:
            return await self._run_dispatched(
                scope, binding, path_params, headers, raw_body, admitted
            )

        async def invoke() -> Response:
            return await self._run_dispatched(
                scope, binding, path_params, headers, raw_body, admitted
            )

        return await self._run_idempotent(
            scope, binding, headers, raw_body, admitted[0], invoke
        )

    async def _run_dispatched(
        self,
        scope: Scope,
        binding: Binding,
        path_params: dict[str, str],
        headers: dict[str, str],
        raw_body: bytes,
        admitted: tuple[Caller[Any] | None, Any, Session | None, Renderer | None],
    ) -> Response:
        principal, query, session, renderer = admitted
        stage = "binding"
        journal_open = journal.current.get() is not None
        try:
            request, collected = self._bound(
                scope, binding, path_params, headers, raw_body, principal, query
            )
            if journal_open:
                journal.note_guard("binding", "passed")
            access = binding.route.access
            if (
                principal is not None
                and access is not None
                and access.user_timing == "after_binding"
            ):
                stage = "user"
                await self._resolve_post_binding_user(
                    binding, principal, request, collected
                )
            stage = "handler"
            return await self._invoke(binding, request, renderer, collected, session)
        except Exception as exc:
            if journal_open:
                journal.note_refusal(stage, exc)
            # Only binding and the action: the checks in ``_admit`` are never
            # remapped by a generated CRUD resource's error mapping.
            mapped = self._crud_error(binding, exc)
            if mapped is exc:
                raise
            raise mapped from exc

    async def _run_idempotent(
        self,
        scope: Scope,
        binding: Binding,
        headers: dict[str, str],
        raw_body: bytes,
        principal: Caller[Any] | None,
        invoke: Callable[[], Awaitable[Response]],
    ) -> Response:
        policy = cast("Idempotency", binding.route.idempotent)
        raw_key = headers.get(policy.header.lower())
        if raw_key is None:
            if policy.required:
                raise HTTPError(HTTPStatus.BAD_REQUEST, "missing_idempotency_key")
            return await invoke()
        clean_key = validate_idempotency_key(raw_key, policy.max_key_length)
        if clean_key is None:
            raise HTTPError(HTTPStatus.BAD_REQUEST, "invalid_idempotency_key")
        raw_query = scope.get("query_string", b"")
        req_hash = request_fingerprint(
            binding.route.method,
            str(scope.get("path", "")),
            raw_query if isinstance(raw_query, bytes) else b"",
            raw_body,
        )
        caller_id = str(principal.id) if principal is not None else None
        client = scope.get("client")
        skey = storage_key_for(
            policy,
            binding.route.method,
            binding.route.path,
            clean_key,
            caller_id,
            # The address only: the port changes with every connection.
            str(client[0]) if client and client[0] else None,
        )
        storage = policy.resolve_storage()
        outcome, record = await _claim_with_wait(storage, skey, req_hash, policy)
        if outcome == "replay" and record is not None:
            replayed_headers = [
                (k.encode("latin-1"), v.encode("latin-1")) for k, v in record.headers
            ]
            replayed_headers.append((b"idempotency-replayed", b"true"))
            return Response(record.status, record.body, replayed_headers)
        if outcome == "mismatch":
            raise HTTPError(HTTPStatus.UNPROCESSABLE_ENTITY, "idempotency_key_reused")
        if outcome == "in_flight":
            raise HTTPError(HTTPStatus.CONFLICT, "idempotency_in_flight")
        try:
            response = await invoke()
        except BaseException:
            await storage.release(skey, req_hash)
            raise
        if (
            response.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            or response.stream is not None
            or len(response.body) > policy.max_body_bytes
        ):
            await storage.release(skey, req_hash)
            return response
        await storage.complete(
            skey,
            req_hash,
            response.status,
            # A cookie is a credential of the first answer (a session token): it is
            # never written to the store, so a replay has none.
            tuple(
                (k.decode("latin-1"), v.decode("latin-1"))
                for k, v in response.headers
                if k.lower() != b"set-cookie"
            ),
            response.body,
            policy.ttl,
        )
        return response

    async def _resolve_post_binding_user(
        self,
        binding: Binding,
        principal: Caller[Any] | None,
        request: Request | None,
        collected: dict[str, Any],
    ) -> None:
        """Resolve ``Access(user=...)`` after binding when ``user_timing`` is
        ``'after_binding'``."""
        access = binding.route.access
        if access is None or access.user_timing != "after_binding" or principal is None:
            return
        resolved = await resolve_user(
            access, principal, binding.route.path, binding.route.method
        )
        if request is not None:
            request.user = resolved
        for param in binding.params:
            if param.source == "principal":
                collected[param.name] = resolved

    async def _admit(
        self, scope: Scope, binding: Binding, headers: dict[str, str]
    ) -> tuple[Caller[Any] | None, Any, Session | None, Renderer | None]:
        """The session, CSRF, authorization, rate limit and content negotiation
        of a request: its principal, parsed query, session and renderer. With a
        journal open, each guard that ran is noted with its verdict."""
        route = binding.route
        journal_open = journal.current.get() is not None
        if (
            not binding.needs_session
            and route.access is None
            and route.rate_limit is None
            and not journal_open
        ):
            renderer = negotiate(headers.get("accept", ""), route.renderers)
            if renderer is None and route.on_not_acceptable is None:
                raise _not_acceptable_error("", route.renderers)
            return None, None, None, renderer
        trail: list[str] | None = [] if journal_open else None
        try:
            admitted = await self._admit_stages(scope, binding, headers, trail)
        except Exception as exc:
            _record_admit_refusal(trail, exc)
            raise
        for stage in trail or ():
            journal.note_guard(stage, "passed")
        return admitted

    async def _admit_stages(
        self,
        scope: Scope,
        binding: Binding,
        headers: dict[str, str],
        trail: list[str] | None,
    ) -> tuple[Caller[Any] | None, Any, Session | None, Renderer | None]:
        access = binding.route.access
        query = principal = None
        session: Session | None = None
        if binding.needs_session:
            _enter(trail, "session")
            session = await self._request_session(headers)
            self._check_session_csrf(binding, scope, headers, session)
        if (
            access is not None
            and binding.is_unsafe_method
            and (cookie_header := headers.get("cookie"))
            and cookie_auth_present(access.auth, cookie_header)
        ):
            self._check_cookie_auth_origin(scope, headers)
        if access is not None:
            # Parsed once: authentication and the request share the result.
            _enter(trail, "authentication")
            query = parse_query(scope.get("query_string", b""))
            principal = await authorize(
                access,
                headers,
                query,
                route=binding.route.path,
                method=binding.route.method,
                session=session,
                defer_post_binding=True,
            )
        if binding.route.rate_limit is not None:
            _enter(trail, "rate_limit")
            await self._rate_limit(binding, scope.get("client"), principal)
        _enter(trail, "negotiation")
        accept = headers.get("accept", "")
        renderer = negotiate(accept, binding.route.renderers)
        if renderer is None and binding.route.on_not_acceptable is None:
            raise _not_acceptable_error("", binding.route.renderers)
        return principal, query, session, renderer

    async def _request_session(self, headers: dict[str, str]) -> Session:
        """Load the route's single session from its cookie before auth."""
        settings = self.ctx.get(SessionSettings)
        cookies = core.parse_cookie_header(headers.get("cookie", ""))
        return await Session.from_cookie(
            self.ctx.get(SessionStore), cookies.get(settings.cookie_name), settings
        )

    def _check_session_csrf(
        self,
        binding: Binding,
        scope: Scope,
        headers: dict[str, str],
        session: Session,
    ) -> None:
        """Reject cross-site unsafe requests using a session cookie."""
        if binding.route.method in {"GET", "HEAD", "OPTIONS"} or session.is_new:
            return
        if not self._origin_allowed(scope, headers):
            raise HTTPError(HTTPStatus.FORBIDDEN, "csrf_rejected")
        csrf = headers.get("x-csrf-token", "")
        if not csrf or not session.verify_csrf(csrf):
            raise HTTPError(HTTPStatus.FORBIDDEN, "csrf_rejected")

    def _check_cookie_auth_origin(self, scope: Scope, headers: dict[str, str]) -> None:
        """Require browser same-origin evidence for unsafe cookie-auth requests.

        Unlike SessionAuth, a JWT cookie has no server-side CSRF token to
        verify. Require an Origin or Fetch Metadata signal and reject anything
        that is not same-origin before credentials reach the provider.
        """
        unproven = headers.get("origin") is None and (
            headers.get("sec-fetch-site", "") != "same-origin"
        )
        if unproven or not self._origin_allowed(scope, headers):
            raise HTTPError(HTTPStatus.FORBIDDEN, "csrf_rejected")

    def _origin_allowed(self, scope: Scope, headers: dict[str, str]) -> bool:
        """A listed ``security.trusted_origins`` entry, or the request's own
        origin as far as ``Origin`` and Fetch Metadata tell."""
        origin = headers.get("origin")
        if origin is not None and normalized_origin(origin) in self.trusted_origins:
            return True
        return same_site_origin(
            origin,
            headers.get("sec-fetch-site", ""),
            headers.get("host", ""),
            str(scope.get("scheme") or "http"),
        )

    async def _rate_limit(
        self,
        binding: Binding,
        client: tuple[str, int] | None,
        principal: object | None,
    ) -> None:
        """Ask the route's policy before the body is read. Only the policy's own
        ``TooManyRequests`` refuses with 429; any other failure of the policy or
        its store fails closed with a generic 503 that names nothing."""
        route = binding.route
        policy = cast("RateLimitPolicy", route.rate_limit)
        context = RateLimitContext(
            method=route.method,
            route=route.path,
            client=str(client[0]) if client and client[0] else None,
            caller=cast("Caller[Any] | None", principal),
            lookup=self.ctx.get,
        )
        if (
            isinstance(policy, RateLimit)
            and type(policy).check is RateLimit.check
            and type(policy).acheck is RateLimit.acheck
        ):
            await self._builtin_limit(policy, context, route)
            return
        try:
            await self._call_policy(policy, context)
        except TooManyRequests as refusal:
            if not valid_refusal(refusal):
                log.error(
                    "the rate limit policy of %s %s failed", route.method, route.path
                )
                self._record_limit("unavailable")
                raise HTTPError(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "rate_limit_unavailable",
                    RETRY_LATER,
                ) from None
            self._record_limit("refused")
            await announce_rate_limited(policy, route, refusal)
            raise
        except ExecutorSaturated:
            self._record_limit("unavailable")
            raise HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER
            ) from None
        except Exception:
            log.error("the rate limit policy of %s %s failed", route.method, route.path)
            self._record_limit("unavailable")
            raise HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "rate_limit_unavailable", RETRY_LATER
            ) from None
        self._record_limit("allowed")

    async def _call_policy(
        self, policy: RateLimitPolicy, context: RateLimitContext
    ) -> None:
        if (
            isinstance(policy, RateLimit)
            and type(policy).acheck is not RateLimit.acheck
        ):
            await policy.acheck(context)
            return
        if inspect.iscoroutinefunction(policy.check):
            await policy.check(context)
            return
        result = await self.executor.run(policy.check, context)
        if inspect.isawaitable(result):
            await result

    def _record_limit(self, decision: str) -> None:
        if self.rate_limit_metrics is not None:
            self.rate_limit_metrics.record(decision)

    def _builtin_limiters(self) -> Iterator[RateLimit]:
        for binding in self.bindings:
            policy = binding.route.rate_limit
            if (
                isinstance(policy, RateLimit)
                and type(policy).check is RateLimit.check
                and type(policy).acheck is RateLimit.acheck
            ):
                yield policy

    def attach_rate_limit_metrics(self, metrics: core.RateLimitMetrics | None) -> None:
        """Count rate limit decisions into the server's metrics: the built-in
        limiters count themselves, the pipeline counts the application's policies."""
        if metrics is None:
            return
        self.rate_limit_metrics = metrics
        for policy in self._builtin_limiters():
            policy.attach_metrics(metrics)

    async def _release_rate_limits(self, _: ModuleContext) -> None:
        """At shutdown, drop what the limiters bound to this worker's database."""
        self.rate_limit_metrics = None
        for policy in self._builtin_limiters():
            policy.release()

    def uses_rate_limit(self) -> bool:
        return any(binding.route.rate_limit is not None for binding in self.bindings)

    async def _builtin_limit(
        self, policy: RateLimit, limit_context: RateLimitContext, route: Route
    ) -> None:
        """The built-in limiter: no executor, the decision is an awaitable of the
        native core. Any failure of the limiter or its storage fails closed with
        503 (``on_error="closed"``; ``"open"`` never raises)."""
        try:
            decision = await policy.adecide(limit_context)
        except Exception as error:
            if not isinstance(error, core.RateLimitUnavailable):
                self._record_limit("unavailable")  # Rust counted the storage ones
            log.error("the rate limit of %s %s failed", route.method, route.path)
            raise HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "rate_limit_unavailable", RETRY_LATER
            ) from None
        if not decision.allowed:
            refusal = policy.refusal(decision)
            await announce_rate_limited(policy, route, refusal)
            raise refusal
        extra = policy.header_items(decision)
        if extra:
            context.rate_limit_headers.set(extra)

    async def _body(self, source: BodySource, declared: str) -> bytes:
        """The request body, refused before reading anything when the declared
        length is above the limit."""
        limit = self.app.runtime.max_body_bytes
        if declared.isascii() and declared.isdigit() and int(declared) > limit:
            raise HTTPError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large")
        return await source.read(limit)

    def _check_request_sizes(self, scope: Scope, header_total: int) -> None:
        """Raise for oversized query/header bytes before parsing or routing."""
        if len(scope.get("query_string", b"")) > self.app.runtime.max_query_bytes:
            raise HTTPError(HTTPStatus.REQUEST_URI_TOO_LONG, "uri_too_long")
        if header_total > self.app.runtime.max_header_bytes:
            raise HTTPError(
                HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "headers_too_large"
            )

    def _policy_response(
        self, scope: Scope, headers: dict[str, str]
    ) -> Response | None:
        """The host, CORS preflight and HTTPS redirect policies, in that order:
        an answer, ``None`` to go on, or a refusal raised."""
        if (
            self.hosts is None
            and self.cors is None
            and not self.has_route_cors
            and not self.security.redirect_https
        ):
            return None
        if self._unchecked_host(scope, headers):
            return None  # no preflight, and no redirect to a host nobody allowed
        preflight = self._preflight(scope, headers)
        if preflight is not None:
            return preflight
        settings = self.app.settings
        return https_redirect(
            scope, headers, settings if isinstance(settings, AppSettings) else None
        )

    def _unchecked_host(self, scope: Scope, headers: dict[str, str]) -> bool:
        """``False`` for an allowed host. ``True`` for a ``GET`` or ``HEAD`` of a
        ``check_host=False`` action under any other host. Everything else under
        such a host is refused."""
        if self.hosts is None or self.hosts.exempts(scope):
            return False
        try:
            self.hosts.check(headers.get("host", ""))
        except HTTPError:
            if not (
                scope["method"] in {"GET", "HEAD"}
                and routed_path(scope) in self.host_exempt
                and names_one_host(scope, headers)
            ):
                if self.scopes.host_refusal is not None:
                    context.route_answer.set(RouteAnswer(True, True, host_refusal=True))
                raise
            return True
        return False

    def _preflight(self, scope: Scope, headers: dict[str, str]) -> Response | None:
        """Answer a CORS preflight, or refuse it."""
        policy = self._preflight_policy(scope, headers)
        if policy is None:
            return None
        if policy is self.cors:
            return policy.answer(scope["method"], headers)
        try:
            response = policy.answer(scope["method"], headers)
        except HTTPError:
            # A refusal carries this route's policy.
            context.route_cors.set(policy)
            raise
        if response is not None:
            context.route_cors.set(policy)
        return response

    def _preflight_policy(
        self, scope: Scope, headers: dict[str, str]
    ) -> CorsPolicy | None:
        """The policy that answers a preflight: the one of the route the browser
        asks about (the method in ``Access-Control-Request-Method`` on this path)
        when it declares its own, else the application's."""
        asked = headers.get("access-control-request-method")
        if not self.has_route_cors or scope["method"] != "OPTIONS" or not asked:
            return self.cors
        raw_path = scope.get("raw_path")
        try:
            path = scope["path"] if raw_path is None else self.raw_target(raw_path)
        except HTTPError:
            return self.cors
        found = self.app.lookup(asked, path)
        if isinstance(found, Found):
            return self.route_cors[found.action] or self.cors
        return self.cors

    def _is_document_request(self, scope: Scope) -> bool:
        return bool(
            scope["method"] in {"GET", "HEAD"} and scope["path"] == self.app.openapi_url
        )

    def _route_for_405(self, path: str, allowed: list[str]) -> str | None:
        if not allowed:
            return None
        resolved = self.app.lookup(allowed[0], path)
        if isinstance(resolved, Found):
            return self.bindings[resolved.action].route.path
        return None

    def _route_method_not_allowed(
        self, method: str, path: str, allowed: list[str], raw_path: bytes | None
    ) -> tuple[int, dict[str, str]]:
        found = self.app._lookup_method_not_allowed(method, path, allowed)
        if isinstance(found, Found):
            params = found.params if raw_path is None else decode_params(found.params)
            return found.action, params
        if self.app.errors.formatter is not None:
            matched_route = self._route_for_405(path, found.allowed)
            if matched_route is not None:
                req_method, req_path, _, query_str = context.request_meta.get()
                context.request_meta.set(
                    (req_method, req_path, matched_route, query_str)
                )
        allow = ", ".join(found.allowed).encode()
        raise HTTPError(
            HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", [(b"allow", allow)]
        )

    def _route(self, scope: Scope) -> tuple[int, dict[str, str]]:
        raw_path = scope.get("raw_path")
        path = scope["path"] if raw_path is None else self.raw_target(raw_path)
        method = scope["method"]
        raw = self.app._router.find(method, path)
        if raw is None:
            raise HTTPError(HTTPStatus.NOT_FOUND, "not_found")
        head, tail = raw
        if isinstance(head, int) and isinstance(tail, dict):
            return head, tail if raw_path is None else decode_params(tail)
        if isinstance(head, str) and isinstance(tail, list):
            return self._route_method_not_allowed(method, path, tail, raw_path)
        raise RuntimeError("unexpected router answer")

    @staticmethod
    def raw_target(raw_path: bytes) -> str:
        try:
            return raw_path.split(b"?", 1)[0].decode("ascii")
        except UnicodeDecodeError:
            raise HTTPError(HTTPStatus.BAD_REQUEST, "bad_path_encoding") from None

    async def _invoke(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
        session: Session | None = None,
    ) -> Response:
        """Run the handler; with ``atomic=True`` inside a transaction that
        commits only after the output is encoded, and rolls back on any error
        before it becomes an HTTP response."""
        if binding.session_params and session is None:
            if request is None:
                raise RuntimeError("a handler requiring Session has no request")
            session = await Session.from_cookie(
                self.ctx.get(SessionStore),
                request.COOKIES.get(self.ctx.get(SessionSettings).cookie_name),
                self.ctx.get(SessionSettings),
            )
            kwargs = {**kwargs, binding.session_params[0].name: session}
        if session is not None and binding.session_params:
            kwargs = {**kwargs, binding.session_params[0].name: session}
        response = await self._invoke_bound(binding, request, renderer, kwargs)
        if session is not None:
            cookie = await session.commit()
            if cookie is not None:
                response.headers.append(encode_header(*cookie))
        return response

    async def _invoke_bound(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
    ) -> Response:
        """Keep streaming and transaction handling behind the session commit."""
        if binding.streams:
            return await self._invoke_streaming(binding, request, renderer, kwargs)
        if binding.route.atomic:
            return await self._invoke_atomic(binding, request, renderer, kwargs)
        if binding.stream_capable:
            return await self._invoke_streaming(binding, request, renderer, kwargs)
        return await self._call(binding, request, renderer, kwargs)

    async def _invoke_atomic(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
    ) -> Response:
        """Run a transactional action. A generated CRUD write that owns its
        transaction is run again when the database rolls it back to break a
        deadlock; a handwritten action is never repeated."""
        database = self.ctx.get(Database)
        handler = binding.route.handler
        repeatable = (
            getattr(handler, REPEATABLE, None) is handler and database.active() is None
        )
        attempts = DEADLOCK_ATTEMPTS if repeatable else 1
        # A changed row is read afresh once: a hook that really rewrites a
        # server column must not run every attempt.
        reread = True
        for attempt in range(1, attempts):
            try:
                return await self._transaction(
                    binding,
                    request,
                    renderer,
                    kwargs,
                    retry=attempt > 1,
                    again=reread,
                )
            except Deadlock as broken:
                reread = reread and not isinstance(broken, StaleRow)
                await asyncio.sleep(secrets.randbelow(10 * attempt) / 1000)
        return await self._transaction(
            binding, request, renderer, kwargs, retry=attempts > 1
        )

    async def _transaction(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
        *,
        retry: bool,
        again: bool = False,
    ) -> Response:
        stream_to_discard: Streamed | None = None
        try:
            async with self.ctx.get(Database).atomic(commit_on_error=True) as scope:
                if scope.state is not None and (retry or again):
                    scope.state.lock_exclusively = retry
                    scope.state.reruns = again
                response = await self._call(binding, request, renderer, kwargs)
                if response.stream is not None:
                    stream_to_discard = response.stream.answer
                    raise ResponseContractError(
                        f"{binding.route.name}: atomic=True cannot return a "
                        "streamed response"
                    )
        finally:
            if stream_to_discard is not None:
                await discard_answer(stream_to_discard, self.executor)
        return response

    async def _invoke_streaming(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
    ) -> Response:
        """Run an action that streams: one of the worker's ``max_streams``
        places is taken before the handler runs (a full worker answers 503 and
        the handler does not run), and kept until the head is sent."""
        lease = self.streams.lease()
        if lease is None:
            raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER)
        try:
            response = await self._call(binding, request, renderer, kwargs)
        except BaseException:
            lease.release()
            raise
        if response.stream is None:
            lease.release()
        else:
            response.stream.lease = lease
        return response

    async def _streamed(self, binding: Binding, answer: Streamed) -> Response:
        """The answer for a ``Stream``, ``EventStream`` or ``File`` a handler
        returned; its body is closed unsent when the answer is refused."""
        try:
            if not binding.stream_capable:
                raise ResponseContractError(
                    f"{binding.route.name} returned a {type(answer).__name__} "
                    "but its return annotation does not name it; annotate the "
                    f"action with -> {type(answer).__name__}"
                )
            enforce_response(binding, answer)
            return await self._stream_response(answer)
        except BaseException:
            await discard_answer(answer, self.executor)
            raise

    async def _stream_response(self, answer: Streamed) -> Response:
        location = None
        if isinstance(answer, File):
            try:
                location = await core.locate_file(answer.path, answer.root)
            except core.FileLookupBusy as exc:
                raise ExecutorSaturated("every file lookup place is taken") from exc
            if location is None:
                raise HTTPError(HTTPStatus.NOT_FOUND, "not_found")
        return Response(
            answer.status,
            b"",
            list(answer.headers_in(self.cookie_format)),
            StreamHandle(answer, location),
        )

    def _redirect_response(
        self,
        action: RedirectRenderer | Redirect,
        value: object,
        request: Request | None,
        *,
        vary: bool,
    ) -> Response:
        """Build a 3xx redirect response from ``Redirect`` or ``RedirectRenderer``."""
        if isinstance(action, Redirect):
            headers = list(action.headers_in(self.cookie_format))
            if vary and not any(k == b"vary" for k, _ in headers):
                headers.append((b"vary", b"accept"))
            return Response(action.status, b"", headers)
        return Response(
            action.status, b"", action.redirect_headers(value, request, vary=vary)
        )

    async def _call(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        kwargs: dict[str, object],
    ) -> Response:
        row_wire = (
            binding.row_wire
            if binding.row_wire is not None
            and renderer is not None
            and (binding.default_json or is_default_json_renderer(renderer))
            else None
        )
        result = await self._handler_result(binding, request, kwargs, row_wire)
        if isinstance(result, Streamed):
            return await self._streamed(binding, result)
        if isinstance(result, HandlerResponse):
            return self._handed(binding, request, renderer, result)
        if isinstance(result, SparseResult):
            return self._render_result(
                binding, request, renderer, result.value, exact=True
            )
        exact = enforce_response(binding, result)
        return self._render_result(binding, request, renderer, result, exact)

    def _render_result(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        result: object,
        exact: bool,
    ) -> Response:
        route = binding.route
        if (
            binding.default_json
            and renderer is not None
            and route.on_not_acceptable is None
        ):
            if result is not None and route.status not in BODYLESS:
                result = shape_result(binding, result, exact, binding.wire_view)
                body = core.encode_json(result, None, False, None)
                return Response(route.status, body, [_JSON_CONTENT_TYPE])
            no_content = route.status == HTTPStatus.OK
            return Response(HTTPStatus.NO_CONTENT if no_content else route.status)
        return self._render_negotiated(binding, request, renderer, result, exact)

    def _render_negotiated(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        result: object,
        exact: bool,
    ) -> Response:
        route = binding.route
        accept = "" if request is None else request.headers.get("accept", "")
        resolved = _resolve_renderer(route, renderer, result, accept)
        vary = len(route.renderers) > 1 or route.on_not_acceptable is not None
        if isinstance(resolved, (RedirectRenderer, Redirect)):
            return self._redirect_response(resolved, result, request, vary=vary)
        if result is not None and route.status not in BODYLESS:
            # a built-in renderer encodes the declared fields itself (one type
            # lookup per request); any other takes objects as a readable view
            view = resolved.consumes_objects and (
                type(resolved) not in BUILTIN_OBJECTS or binding.wire_view
            )
            result = shape_result(binding, result, exact, view)
            shown = result if resolved.consumes_objects else encode(result)
            if request is None:  # only the stock JSON renderer runs without one
                body = core.encode_json(shown, None, False, None)
            else:
                body = resolved.render(shown, request)
            return Response.rendered(
                route.status,
                body,
                resolved.content_type,
                vary,
                resolved.response_headers(shown),
            )
        no_content = route.status == HTTPStatus.OK
        return Response(HTTPStatus.NO_CONTENT if no_content else route.status)

    def _handed(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        result: HandlerResponse,
    ) -> Response:
        """A ``Response`` the action built, or an ``http.Answer`` to render."""
        if isinstance(result, Answer):
            return self._typed_answer(binding, request, renderer, result)
        return Response(
            result.status, result.body, result.headers_in(self.cookie_format)
        )

    def _typed_answer(
        self,
        binding: Binding,
        request: Request | None,
        renderer: Renderer | None,
        answer: Answer,
    ) -> Response:
        """An ``http.Answer`` checked against the annotation or ``responses=``
        and rendered like a plain result, with its own headers."""
        route = binding.route
        status = answer_status(route, binding.return_hint, answer)
        headers = answer_headers(route, answer.headers_in(self.cookie_format))
        value = answer.value
        accept = "" if request is None else request.headers.get("accept", "")
        resolved = _resolve_renderer(route, renderer, value, accept)
        vary = len(route.renderers) > 1 or route.on_not_acceptable is not None
        if isinstance(resolved, (RedirectRenderer, Redirect)):
            redirect = self._redirect_response(resolved, value, request, vary=vary)
            redirect.headers.extend(headers)
            return redirect
        view = resolved.consumes_objects and (
            type(resolved) not in BUILTIN_OBJECTS or binding.wire_view
        )
        if status == route.status:
            exact = enforce_response(binding, value)
            if value is not None and status not in BODYLESS:
                value = shape_result(binding, value, exact, view)
        elif (body := other_body(route, status, value)) is not None:
            value = narrow_instance(body, cast("Schema", value), view)
        if value is None or status in BODYLESS:
            return Response(status, b"", headers)
        shown = value if resolved.consumes_objects else encode(value)
        if request is None:  # only the stock JSON renderer runs without one
            content = core.encode_json(shown, None, False, None)
        else:
            content = resolved.render(shown, request)
        rendered = Response.rendered(
            status,
            content,
            resolved.content_type,
            vary,
            resolved.response_headers(shown),
        )
        rendered.headers.extend(headers)
        return rendered

    async def _native_authorize(
        self,
        binding: Binding,
        args: dict[str, object],
        input_error: NativeInputError | None,
        native: NativeBody | None,
    ) -> dict[str, object]:
        """Authenticate before anything else the request carries is judged, in
        the order of the full pipeline: a bad path encoding and a malformed
        query string first, then the credentials, then the rate limit.
        Negotiation, body and validation errors wait until the caller is
        known and admitted."""
        access = binding.route.access
        if native is None:
            raise RuntimeError(  # pragma: no cover - routing excludes this state
                "native guarded route without its request data"
            )
        if input_error is not None and input_error[0] == "bad_path_encoding":
            raise native_input_exception(input_error)
        principal = None
        if access is not None and native.principal is not None:
            principal = await admit_native(
                access,
                native.principal,
                binding.route.path,
                binding.route.method,
            )
        elif access is not None:
            query = parse_query(native.query) if native.query else {}
            principal = await authorize(
                access,
                _auth_headers(native),
                query,
                route=binding.route.path,
                method=binding.route.method,
            )
        if binding.route.rate_limit is not None:
            client = effective_client(native.client, native.headers, self.proxy_policy)
            await self._rate_limit(binding, client, principal)
        name = binding.principal_name
        return args if name is None else {**args, name: principal}

    async def _native_arguments(
        self,
        binding: Binding,
        args: dict[str, object],
        input_error: NativeInputError | None,
        body: NativeBody | None,
    ) -> dict[str, object]:
        """``_native_inputs``, with a binding failure answered as the route's
        ``input_errors`` say."""
        try:
            return await self._native_inputs(binding, args, input_error, body)
        except ValidationError as exc:
            mapped = self._input_error(binding, exc)
            if mapped is exc:
                raise
            raise mapped from exc

    async def _native_inputs(
        self,
        binding: Binding,
        args: dict[str, object],
        input_error: NativeInputError | None,
        body: NativeBody | None,
    ) -> dict[str, object]:
        """Admit the caller, then judge the request values: the handler
        arguments, or the error the full pipeline would answer."""
        route = binding.route
        if route.access is not None or route.rate_limit is not None:
            args = await self._native_authorize(binding, args, input_error, body)
        if binding.body_param is not None:
            return await self._native_body_args(binding, args, input_error, body)
        if binding.query_param is not None:
            return self._native_query_args(binding, args, input_error, body)
        if input_error is not None:
            raise native_input_exception(input_error)
        return args

    def _native_query_args(
        self,
        binding: Binding,
        args: dict[str, object],
        input_error: NativeInputError | None,
        native: NativeBody | None,
    ) -> dict[str, object]:
        """The handler arguments of a ``Query[Schema]`` action: a malformed
        query string first, then every path and query problem in declaration
        order."""
        param = binding.query_param
        if param is None or native is None:
            raise RuntimeError(  # pragma: no cover - routing excludes this state
                "native query route without its request data"
            )
        invalid = input_error is not None and input_error[0] == "validation_error"
        if input_error is not None and not invalid:
            raise native_input_exception(input_error)
        query = parse_query(native.query)
        errors = (
            [native_detail(*item) for item in input_error[3]]
            if invalid and input_error
            else []
        )
        value: object = None
        try:
            value = param.from_queryschema(RequestData(query=query))
        except ValidationError as exc:
            errors.extend(exc.details)
        if errors:
            order = {name: i for i, name in enumerate(binding.native_input_names)}
            errors.sort(key=lambda d: order.get(d.path.split(".", 1)[0], 0))
            raise ValidationError(errors)
        return binding.complete_native_args(args, (param.name, value))

    @staticmethod
    def _require_body_source(
        body: NativeBody | None,
    ) -> tuple[NativeBody, BodySource]:
        if body is None or body.source is None:
            raise RuntimeError(  # pragma: no cover - routing excludes this state
                "native body route without its request data"
            )
        return body, body.source

    async def _native_body_args(
        self,
        binding: Binding,
        args: dict[str, object],
        input_error: NativeInputError | None,
        body: NativeBody | None,
    ) -> dict[str, object]:
        """The handler arguments of a body method, failing in the order of the
        full pipeline: path and negotiation, body read, query syntax, body
        parse, then every path, query and body problem in declaration order."""
        param = binding.body_param
        if param is None:
            raise RuntimeError(  # pragma: no cover - routing excludes this state
                "native body route without a body parameter"
            )
        invalid = input_error is not None and input_error[0] == "validation_error"
        if (
            input_error is not None
            and not invalid
            and input_error[0] != "invalid_query"
        ):
            raise native_input_exception(input_error)
        body, source = self._require_body_source(body)
        headers = _native_headers(body)
        raw = await self._body(source, headers.get("content-length", ""))
        if input_error is not None and not invalid:
            raise native_input_exception(input_error)
        content_type = headers.get("content-type", "")
        parser = choose(binding.route.parsers, media_type(content_type))
        errors = (
            [native_detail(*item) for item in input_error[3]]
            if invalid and input_error
            else []
        )
        typed = self._typed_body(param, parser, raw) if not errors else None
        if typed is not None:
            return binding.complete_native_args(args, (param.name, typed))
        parsed = parser.parse(raw, content_type)
        tree = parsed.fields if param.text and parser.forms else parsed.data
        value: object = None
        try:
            value = param.from_body(RequestData(body=tree))
        except ValidationError as exc:
            errors.extend(exc.details)
        if errors:
            order = {name: i for i, name in enumerate(binding.native_input_names)}
            errors.sort(key=lambda d: order.get(d.path.split(".", 1)[0], 0))
            raise ValidationError(errors)
        return binding.complete_native_args(args, (param.name, value))

    @staticmethod
    def _typed_body(param: Param, parser: Parser, raw: bytes) -> object | None:
        """The body parameter read from the bytes in one pass by Rust, or
        ``None`` when the ordinary parse and validation must run (a custom or
        non-JSON parser, a form source, invalid input, hooks or checks)."""
        schema = param.schema
        if schema is None or param.text or type(parser) is not JSONParser:
            return None
        if not is_native_parser(parser):
            return None
        return schema.validate_json(raw)

    async def _call_native(
        self,
        binding: Binding,
        args: dict[str, object],
        native: NativeBody | None = None,
        defer: bool = False,
    ) -> Response:
        """Run a selected no-Request JSON handler and encode through Rust; with
        ``atomic=True`` the commit follows the encoding, as in ``_invoke``."""
        try:
            if not binding.route.atomic:
                return await self._native_result(binding, args, native, defer=defer)
            async with self.ctx.get(Database).atomic(commit_on_error=True):
                return await self._native_result(binding, args, native, defer=defer)
        except Exception as exc:
            mapped = self._db_error(binding, exc)
            if mapped is exc:
                raise
            raise mapped from exc

    async def _native_result(
        self,
        binding: Binding,
        args: dict[str, object],
        native: NativeBody | None = None,
        defer: bool = False,
    ) -> Response:
        route = binding.route
        result = await self._handler_result(
            binding, None, binding.complete_native_args(args)
        )
        if isinstance(result, HandlerResponse):
            return await self._plain_response(binding, result)
        # A deferred exact list is checked while Rust encodes it (`Response.strict`).
        fused = defer and binding.fused_check and type(result) is list
        exact = False if fused else enforce_response(binding, result)
        if result is not None and route.status not in BODYLESS:
            result = shape_result(binding, result, exact, binding.wire_view)
            return self._native_rendered(
                binding, result, native, defer=defer, strict=fused
            )
        if route.status == HTTPStatus.OK:
            return Response(HTTPStatus.NO_CONTENT)
        return Response(route.status)

    async def _plain_response(
        self, binding: Binding, result: HandlerResponse
    ) -> Response:
        if isinstance(result, Answer):  # gated off this lane when the action names it
            answer_status(binding.route, binding.return_hint, result)
        if isinstance(result, Streamed):  # a native handler is never annotated
            return await self._streamed(binding, result)  # pragma: no cover
        return Response(
            result.status, result.body, result.headers_in(self.cookie_format)
        )

    def _native_rendered(
        self,
        binding: Binding,
        result: object,
        native: NativeBody | None,
        defer: bool = False,
        strict: bool = False,
    ) -> Response:
        """Render with the renderer ``Accept`` selects among the route's
        built-in renderers, which never read the ``Request``."""
        route = binding.route
        if binding.default_json:
            if defer:
                return Response(
                    route.status,
                    b"",
                    [(b"content-type", b"application/json")],
                    payload=result,
                    strict=strict,
                )
            body = core.encode_json(result, None, False, None)
            return Response.rendered(route.status, body, "application/json", False)
        if len(route.renderers) == 1:
            renderer = route.renderers[0]
        else:
            if native is None:
                raise RuntimeError(  # pragma: no cover - routing excludes this state
                    "native multi-renderer route without its headers"
                )
            accept = _native_headers(native).get("accept", "")
            chosen = negotiate(accept, route.renderers)
            if chosen is None:
                raise RuntimeError(  # pragma: no cover - routing excludes this state
                    "native route answered an unacceptable request"
                )
            resolved = _resolve_renderer(route, chosen, result, accept)
            if not isinstance(resolved, Renderer):  # pragma: no cover - gated off
                raise RuntimeError("native route resolved a non-renderer")
            renderer = resolved
        shown = result if renderer.consumes_objects else encode(result)
        body = renderer.render(shown, cast("Request", None))
        many = len(route.renderers) > 1
        return Response.rendered(route.status, body, renderer.content_type, many)

    async def _handler_result(
        self,
        binding: Binding,
        request: Request | None,
        kwargs: dict[str, object],
        row_wire: object | None = None,
    ) -> object:
        """Call an async handler in its task or a sync handler in the executor."""
        route = binding.route
        if binding.resource_params:
            kwargs = {
                **kwargs,
                **{
                    param.name: self.ctx.get(param.resource_type)
                    for param in binding.resource_params
                    if param.resource_type is not None
                },
            }
        if row_wire is not None:
            kwargs = {**kwargs, "_row_plan": row_wire}
        owner = (route.owner(),) if route.owner is not None else ()
        if binding.takes_request:
            if request is None:
                raise RuntimeError("a handler requiring Request has no request")
            args = (*owner, request)
        else:
            args = owner
        try:
            if binding.is_async:
                handler = cast("Callable[..., Awaitable[object]]", route.handler)
                return await handler(*args, **kwargs)
            result = await self.executor.run(route.handler, *args, **kwargs)
            if inspect.isawaitable(result):
                return await result
            return result
        except ExecutorSaturated:
            raise HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "overloaded", RETRY_LATER
            ) from None


def enforce_response(binding: Binding, result: object) -> bool:
    """With ``validate_response=True``, refuse a result the annotation does not
    allow; the error names the action, never the value. ``True`` when the same
    pass proved a list holds exactly the declared item Schema (nothing to narrow)."""
    check = binding.response_check
    if check is None or binding.route.status in BODYLESS:
        return False
    scan = binding.response_scan
    if scan is not None:
        verdict = scan(result)
        if verdict:
            return verdict == 1
    elif check(result):
        return False
    raise ResponseContractError(
        f"{binding.route.name} returned a {type(result).__name__} that does not "
        f"match its return annotation {binding.response_annotation}"
    )


async def announce_rate_limited(
    policy: object, route: Route, refusal: TooManyRequests
) -> None:
    """Tell the application's ``RateLimited`` handlers, when it has any; the
    429 does not depend on them."""
    bus = listener(RateLimited)
    if bus is not None:
        await bus.notify(
            RateLimited(
                type(policy).__qualname__, route.path, route.method, refusal.retry_after
            )
        )


def valid_refusal(error: TooManyRequests) -> bool:
    """Whether a refusal carries a whole ``retry_after`` of 1..86,400 seconds and
    the matching header (an error built without its constructor does not)."""
    seconds = getattr(error, "retry_after", None)
    headers = getattr(error, "headers", None)
    return (
        type(seconds) is int
        and 1 <= seconds <= MAX_RETRY_AFTER
        and isinstance(headers, dict)
        and headers.get("retry-after") == str(seconds)
    )


BUILTIN_OBJECTS = frozenset({JSONRenderer, XMLRenderer})


def _narrow_value(binding: Binding, result: object, exact: bool, view: bool) -> object:
    if binding.narrow_schema is not None:
        return narrow_result(binding.narrow_schema, result, exact, view)
    if binding.narrow_guide is not None:
        return binding.narrow_guide.narrow(result, view)
    return project_response(binding.response_schema, result, view)


def shape_result(
    binding: Binding, result: object, exact: bool = False, view: bool = False
) -> object:
    """A handler result as the declared annotation shows it: narrowed to the
    Schema its annotation names, wherever the annotation holds one. ``view``: for
    a renderer that reads objects, a narrowed instance is a ``core.Narrowed``
    (it reads as the declared Schema) and not its dumped dict."""
    if isinstance(result, (ResultPage, OffsetPage)):
        envelope = binding.page_envelope
        attached = getattr(result, "envelope", None)
        raw_declared = (
            getattr(binding.route.pagination, "envelope", None)
            if binding.route.pagination is not None
            else None
        )
        if attached is not None and attached not in {envelope, raw_declared}:
            raise ResponseContractError(
                f"{binding.route.name} returned a page with an undeclared envelope"
            )
        if envelope is not None:
            narrowed = _narrow_value(
                binding, result, exact, view=_envelope_reads_views(binding, result)
            )
            return shape_page_envelope(binding, envelope(narrowed), view)
    return _narrow_value(binding, result, exact, view)


def _envelope_reads_views(binding: Binding, page: object) -> bool:
    """Whether the envelope needs its items as ``core.Narrowed`` views. A
    ``Schema`` envelope built from items that are all exactly the declared
    ``Schema`` takes them as they are, and its own compiled check can vouch for
    them; a callable, or an item that needs narrowing, gets the views."""
    items = getattr(page, "items", None)
    return not (
        binding.narrow_schema is not None
        and isinstance(binding.page_envelope_return, type)
        and issubclass(binding.page_envelope_return, Schema)
        and type(items) is list
        and core.all_exact(items, binding.narrow_schema)
    )


def shape_page_envelope(binding: Binding, value: object, view: bool) -> object:
    check = binding.page_envelope_check
    if check is not None and not check(value):
        raise ResponseContractError(
            f"{binding.route.name} pagination envelope returned a "
            f"{type(value).__name__} that does not match its return "
            f"annotation {binding.page_envelope_annotation}"
        )
    schema = binding.page_envelope_schema
    if schema is not None and isinstance(value, schema):
        return narrow_instance(schema, value, view)
    if binding.page_envelope_guide is not None:
        return binding.page_envelope_guide.narrow(value, view)
    return value


def narrow_instance(schema: type[Schema], value: Schema, view: bool = False) -> object:
    """``value`` as the declared ``schema``: itself when it is exactly that
    Schema (or its lazy projection), else what ``schema`` declares: its fields and
    computed values, nested values narrowed by its own field types. A ``schema``
    that overrides ``dump()`` decides: that ``dump()`` runs on the instance,
    restricted to the declared fields. With ``view`` an exact instance is a
    ``core.Narrowed`` too, so that a subclass instance in one of its fields
    reaches a renderer that reads objects as the class its field declares."""
    if type(value) is schema or (
        isinstance(value, _ProjectedItem)
        and value._projected_handle is not None
        and value._schema is schema
    ):
        return core.Narrowed(value, schema) if view else value
    narrowed = core.dump_as(value, schema)
    if narrowed is None:
        return core.declared_dump(value, schema)
    return core.Narrowed(value, schema) if view else narrowed


def narrow_result(
    schema: type[Schema], value: object, exact: bool = False, view: bool = False
) -> object:
    """Shape a handler result declared ``list[S]``, ``Page[S]``, ``CursorPage[S]``
    or ``S | None`` (``schema`` is ``S``): strict subclasses of ``S`` are sent
    with the declared fields only. ``exact``: the validation pass already proved a
    list holds nothing but ``S`` (a view still wraps each of them)."""
    if exact and not view:
        return value
    if isinstance(value, tuple):  # a tuple returned for list[S] is narrowed too
        value = list(value)
    if isinstance(value, list):
        return narrow_items(schema, value, view)
    if isinstance(value, (ResultPage, OffsetPage, CursorPage)):
        return narrow_page(schema, value, view)
    return narrow_instance(schema, value, view) if isinstance(value, schema) else value


def narrow_items(
    schema: type[Schema], items: list[Any], view: bool = False
) -> list[Any]:
    """``items`` with every strict subclass of ``schema`` narrowed to its
    declared fields; the same list when every item is exactly ``schema``."""
    if (
        not view
        and type(items) is not list
        and isinstance(items, _ProjectedList)
        and items._projected_handle is not None
    ):
        lazy = items._schema
        if lazy is schema or not issubclass(lazy, schema):
            return items  # pre-encoded as the declared Schema, or not ours to narrow
    if not view and core.all_exact(items, schema):
        return items
    return [
        narrow_instance(schema, item, view) if isinstance(item, schema) else item
        for item in items
    ]


def narrow_page(
    schema: type[Schema],
    page: ResultPage[Any] | OffsetPage[Any] | CursorPage[Any],
    view: bool = False,
) -> ResultPage[Any] | OffsetPage[Any] | CursorPage[Any]:
    """The same narrowing for the items of a page (a new page when any changed)."""
    if (
        not view
        and isinstance(page, _ProjectedPage)
        and page._projected_handle is not None
    ):
        lazy = page._schema
        if lazy is schema or not issubclass(lazy, schema):
            return page
    narrowed = narrow_items(schema, page.items, view)
    if narrowed is page.items:
        return page
    if isinstance(page, ResultPage):
        result: ResultPage[Any] | OffsetPage[Any] | CursorPage[Any] = ResultPage(
            narrowed,
            page.page,
            page.page_size,
            page.total,
            getattr(page, "envelope", None),
        )
    elif isinstance(page, OffsetPage):
        result = OffsetPage(
            narrowed, page.limit, page.offset, page.total, page.envelope
        )
    else:
        result = CursorPage(narrowed, page.next, page.previous, page.page_size)
    return result


def project_response(
    schema: type[Schema] | None, value: object, view: bool = False
) -> object:
    """Narrow a Schema subclass return value to the declared Schema's fields.

    Exact instances and matching lazy Rust ``_ProjectedItem`` values pass
    through without materialization; other values pass through unchanged.
    """
    if schema is None or not isinstance(value, schema):
        return value
    return narrow_instance(schema, value, view)


def _record_admit_refusal(trail: list[str] | None, exc: Exception) -> None:
    if trail is not None:
        for stage in trail[:-1]:
            journal.note_guard(stage, "passed")
        journal.note_refusal(trail[-1] if trail else "admission", exc)


def _reset_context_tokens(
    req_tokens: tuple[
        contextvars.Token[str | None],
        contextvars.Token[Any] | None,
        tuple[
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
            contextvars.Token[Any] | None,
        ]
        | None,
        contextvars.Token[Any],
        contextvars.Token[Any],
        contextvars.Token[Database | None] | None,
        contextvars.Token[Mailer | None] | None,
        contextvars.Token[Cache | None] | None,
    ],
    nested: bool,
    trace_token: contextvars.Token[TraceContext | None] | None,
    recorder_token: contextvars.Token[Any] | None,
) -> None:
    (
        token,
        meta_token,
        route_tokens,
        runner_token,
        events_token,
        db_token,
        mailer_token,
        cache_token,
    ) = req_tokens
    if cache_token is not None:
        cache_var.reset(cache_token)
    if mailer_token is not None:
        mailer_var.reset(mailer_token)
    events_var.reset(events_token)
    if db_token is not None:
        database_var.reset(db_token)
    context.sync_runner.reset(runner_token)
    if nested and route_tokens is not None:
        _reset_nested_headers(*route_tokens)
    if meta_token is not None:
        context.request_meta.reset(meta_token)
    if trace_token is not None:
        context.trace_context.reset(trace_token)
    elif context.trace_context.get() is not None:
        context.trace_context.set(None)
    if recorder_token is not None:
        context.span_recorder.reset(recorder_token)
    request_id.reset(token)


def _reset_nested_headers(
    headers_token: contextvars.Token[Any] | None,
    rate_token: contextvars.Token[Any] | None,
    cors_token: contextvars.Token[Any] | None,
    answer_token: contextvars.Token[Any] | None,
) -> None:
    if cors_token is not None:
        context.route_cors.reset(cors_token)
    if answer_token is not None:
        context.route_answer.reset(answer_token)
    if rate_token is not None:
        context.rate_limit_headers.reset(rate_token)
    if headers_token is not None:
        context.route_headers.reset(headers_token)


def _extract_trace_headers(
    headers: Sequence[tuple[bytes, bytes]],
) -> tuple[str | None, str | None]:
    tp: str | None = None
    ts: str | None = None
    for raw_name, raw_val in headers:
        name = raw_name.lower()
        if name == b"traceparent" and tp is None:
            tp = raw_val.decode("latin-1")
        elif name == b"tracestate" and ts is None:
            ts = raw_val.decode("latin-1")
    return tp, ts


def _resolve_request_trace(
    trace_headers: tuple[str | None, str | None] | None,
) -> TraceContext:
    if trace_headers is None:
        return TraceContext.from_headers()
    return TraceContext.from_headers(trace_headers[0], trace_headers[1])


def _record_server_span(
    active_trace: TraceContext,
    start_ns: int,
    rid: str,
    status_code: int,
    trace_meta: tuple[str, str] | None,
) -> None:
    recorder = context.span_recorder.get()
    if recorder is None:
        return
    method, path = trace_meta or ("", "")
    name = f"{method} {path}".strip() or "HTTP"
    recorder(
        Span(
            trace_id=active_trace.trace_id,
            span_id=active_trace.span_id,
            parent_span_id=active_trace.parent_span_id,
            name=name,
            kind="server",
            start_ns=start_ns,
            end_ns=time.monotonic_ns(),
            status="error" if status_code >= HTTPStatus.INTERNAL_SERVER_ERROR else "ok",
            attributes={
                "http.method": method,
                "http.route": path,
                "http.status_code": status_code,
                "request.id": rid,
            },
        )
    )


async def _claim_with_wait(
    storage: IdempotencyStorage,
    storage_key: str,
    request_hash: str,
    policy: Idempotency,
) -> tuple[str, Any]:
    outcome, record = await storage.claim(
        storage_key, request_hash, policy.ttl, policy.in_flight_ttl
    )
    if outcome != "in_flight" or policy.wait_timeout <= 0:
        return outcome, record
    deadline = time.monotonic() + policy.wait_timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(0.02)
        outcome, record = await storage.claim(
            storage_key, request_hash, policy.ttl, policy.in_flight_ttl
        )
        if outcome != "in_flight":
            return outcome, record
    return outcome, record
