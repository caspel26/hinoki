"""HTTP method decorators.

Decorators only attach metadata; nothing is registered, opened or started
until the function or API class is passed to ``Hinoki.include``. They
return the original callable unchanged, so signatures stay visible to type
checkers. For standalone actions, ``Hinoki.include`` uses the final decorated
callable. In a ``RouteGroup``, put the HTTP decorator outermost so the group
captures the final callable.
"""

from __future__ import annotations

import contextlib
import inspect
import os
from collections.abc import Callable, Collection, Coroutine, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import date, datetime
from typing import (
    TYPE_CHECKING,
    Any,
    ParamSpec,
    Protocol,
    TypedDict,
    TypeVar,
    Unpack,
    cast,
)

from hinoki.access import Access
from hinoki.auth import Public
from hinoki.dberrors import DbErrors, check_db_errors
from hinoki.errors import (
    APIError,
    ErrorFormatter,
    InputAnswer,
    InputErrors,
    RegistrationError,
    TooManyRequests,
    checked_formatter,
    scoped,
)
from hinoki.fields import UNSET, Unset
from hinoki.pagination import Pagination
from hinoki.parsers import DEFAULT_PARSERS, Parser, check_parsers
from hinoki.renderers import (
    DEFAULT_RENDERERS,
    NotAcceptableAction,
    Renderer,
    check_not_acceptable,
    check_renderers,
)
from hinoki.schemaconfig import Coerce
from hinoki.settings import SecurityHeader, security_headers_of

if TYPE_CHECKING:
    from hinoki.api import API
    from hinoki.http.answer import ResponseSpec
    from hinoki.http.cors import Cors
    from hinoki.http.middleware import Middleware
    from hinoki.idempotency import Idempotency
    from hinoki.ratelimit import RateLimitPolicy
    from hinoki.schema import Schema
    from hinoki.websocket import WebSocketRoute

__all__ = [
    "Includable",
    "Mount",
    "Route",
    "RouteGroup",
    "delete",
    "get",
    "patch",
    "post",
    "put",
    "query",
]

P = ParamSpec("P")
R = TypeVar("R")

ROUTE_ATTR = "__hinoki_route__"
# On the handler of an ``http.Static`` mount, the mount itself: with
# ``THEME_ASSETS_ATTR``, the only routes whose path may end in a ``{*name}``
# tail segment.
STATIC_ATTR = "__hinoki_static__"
# On the handler of a hidden framework route that serves a fixed asset (the
# stylesheet of ui pages): never an MCP tool.
ASSET_ATTR = "__hinoki_asset__"
# On the handler of a framework route that serves a theme's assets from the
# static manifests built when the theme was read (an admin's, a ui
# renderer's): its tail names a file in one of them.
THEME_ASSETS_ATTR = "__hinoki_theme_assets__"
# Marks a ``"/"`` route whose trailing slash survives ``Mount`` joining
# (e.g. ``Admin(trailing_slash=True)`` mounted at ``Mount("/admin", site)``).
KEEP_TRAILING_SLASH_ATTR = "__hinoki_keep_trailing_slash__"
TAIL_MARK = "{*"
MIN_STATUS = 200
MAX_STATUS = 599
MIN_ERROR_STATUS = 400
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MIN_NO_TRANSACTION_REASON = 8
MAX_NO_TRANSACTION_REASON = 200


@dataclass(frozen=True, slots=True)
class NoTransaction:
    """An action that holds no transaction on purpose:
    ``atomic=db.NoTransaction("why")``.

    The action runs as with ``atomic=False``. The reason (8-200 characters, one
    line) is kept on the route, shown by ``hinoki check`` and ``hinoki routes``,
    and satisfies ``HNK-TXN-001``.
    """

    reason: str

    def __post_init__(self) -> None:
        reason = self.reason
        low, high = MIN_NO_TRANSACTION_REASON, MAX_NO_TRANSACTION_REASON
        if (
            not isinstance(reason, str)
            or not low <= len(reason.strip()) <= high
            or len(reason.splitlines()) != 1
        ):
            raise ValueError(
                f"NoTransaction(reason) needs a one-line reason of {low}-{high} "
                "characters"
            )


def _transaction(atomic: bool | Unset | NoTransaction) -> tuple[bool, str | None]:
    """Whether the action is atomic, and the stated reason when it is not."""
    if isinstance(atomic, NoTransaction):
        return False, atomic.reason
    return (False if isinstance(atomic, Unset) else atomic), None


@dataclass(frozen=True, slots=True)
class Route:
    """Declared contract of one action, before it is bound to an application."""

    method: str
    path: str
    handler: Callable[..., object]
    status: int
    access: Access | None
    atomic: bool
    owner: type | None = None
    pagination: Pagination | None = None
    parsers: tuple[Parser, ...] = DEFAULT_PARSERS
    renderers: tuple[Renderer, ...] = DEFAULT_RENDERERS
    errors: tuple[type[APIError], ...] = ()
    validate_response: bool = True
    rate_limit: RateLimitPolicy | None = None
    middleware: tuple[Middleware, ...] = ()
    cors: Cors | None = None
    include_in_schema: bool = True
    tags: tuple[str, ...] = ()
    deprecated: bool | date = False
    operation_id: str | None = None
    access_explicit: bool = False
    public_reason: str | None = None
    check_host: bool = True
    security_headers: bool = True
    request_id: bool = True
    idempotent: Idempotency | None = None
    # Whether a GET also answers HEAD, by running its handler. ``None`` until
    # the application fills in its own default (and on every other method).
    head: bool | None = None
    # Why the action holds no transaction: ``atomic=db.NoTransaction(...)``.
    no_transaction_reason: str | None = None
    # Option names the action stated itself (a class or group default never
    # replaces them) and those that came from the class or group default.
    explicit: frozenset[str] = frozenset()
    inherited: tuple[str, ...] = ()
    # Stated options whose value differs from the class or group default.
    overrode: tuple[str, ...] = ()
    # A generated action whose ``crud(errors=...)`` answers every validation
    # failure itself: the default 422 is not documented for it.
    validation_mapped: bool = False
    # The security headers its answers leave out, from the nearest ``Mount``
    # that names some; ``None`` follows ``security.excluded_headers``.
    excluded_security_headers: tuple[SecurityHeader, ...] | None = None
    # How request validation failures answer, from the action, its class or
    # group, its nearest ``Mount`` or the application; ``None``: ``422``.
    input_errors: InputErrors | None = None
    # How database constraint failures answer on this action, from the action,
    # its class or group, its nearest ``Mount`` or the application.
    db_errors: DbErrors | None = None
    # Query keys refused with ``extra_forbidden``; other unknown keys are ignored.
    forbidden_query: tuple[str, ...] = ()
    query_coerce: Coerce | None = None
    # The other statuses the action answers with an ``http.Answer``.
    responses: tuple[tuple[int, ResponseSpec], ...] = ()
    # Declarative redirect used when no renderer fits the request's ``Accept``.
    on_not_acceptable: NotAcceptableAction | None = None
    # A GET whose JSON answer never changes: Kiso may call the handler once at
    # startup and serve that answer without running Python per request.
    constant: bool = False

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.handler)

    @property
    def name(self) -> str:
        return self.handler.__qualname__


@dataclass(frozen=True, slots=True)
class Options:
    """Keyword options shared by every HTTP method decorator."""

    status: int = 200
    access: Access | Unset | None = UNSET
    atomic: bool | Unset | NoTransaction = UNSET
    pagination: Pagination | None = None
    parsers: Sequence[Parser] | None = None
    renderers: Sequence[Renderer] | None = None
    errors: Sequence[type[APIError]] = ()
    validate_response: bool = True
    rate_limit: RateLimitPolicy | None = None
    middleware: Sequence[Middleware] = ()
    cors: Cors | Unset | None = UNSET
    include_in_schema: bool | Unset = UNSET
    tags: Sequence[str] = ()
    deprecated: bool | date | Unset = UNSET
    operation_id: str | None = None
    access_explicit: bool = False
    public_reason: str | None = None
    check_host: bool = True
    security_headers: bool = True
    request_id: bool = True
    validation_mapped: bool = False
    idempotent: Idempotency | Unset | None = UNSET
    head: bool | Unset = UNSET
    input_errors: InputErrors | InputAnswer | None = None
    db_errors: DbErrors | None = None
    forbidden_query: Collection[str] = ()
    query_coerce: Coerce | None = None
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None
    on_not_acceptable: NotAcceptableAction | None = None
    constant: bool = False

    @property
    def explicit(self) -> frozenset[str]:
        """The options that were stated, not left to a class or group default."""
        named = {
            "access": self.access,
            "atomic": self.atomic,
            "cors": self.cors,
            "idempotent": self.idempotent,
            "include_in_schema": self.include_in_schema,
            "deprecated": self.deprecated,
            "head": self.head,
            "renderers": UNSET if self.renderers is None else self.renderers,
        }
        return frozenset(k for k, v in named.items() if not isinstance(v, Unset))


@dataclass(frozen=True, slots=True)
class ActionDefaults:
    """Defaults a class or group gives its actions; a field stays unset (or empty)
    unless the class or group stated it, so no keyword means no change."""

    access: Access | None = None
    atomic: bool | Unset = UNSET
    errors: tuple[type[APIError], ...] = ()
    tags: tuple[str, ...] = ()
    cors: Cors | Unset | None = UNSET
    include_in_schema: bool | Unset = UNSET
    deprecated: bool | date | Unset = UNSET
    idempotent: Idempotency | Unset | None = UNSET
    head: bool | Unset = UNSET
    input_errors: InputErrors | None = None
    db_errors: DbErrors | None = None
    forbidden_query: tuple[str, ...] = ()
    query_coerce: Coerce | None = None
    renderers: tuple[Renderer, ...] | Unset = UNSET

    def stated(self) -> dict[str, object]:
        """The fields that are set, as the class keywords that would state them."""
        unset = ActionDefaults()
        return {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if getattr(self, f.name) != getattr(unset, f.name)
        }

    def updated(
        self,
        label: str,
        *,
        access: Access | Public | Unset | None = UNSET,
        atomic: bool | Unset = UNSET,
        errors: Sequence[type[APIError]] | Unset = UNSET,
        tags: Sequence[str] | Unset = UNSET,
        cors: Cors | Unset | None = UNSET,
        include_in_schema: bool | Unset = UNSET,
        deprecated: bool | date | Unset = UNSET,
        idempotent: Idempotency | Unset | None = UNSET,
        head: bool | Unset = UNSET,
        input_errors: InputErrors | InputAnswer | None = None,
        db_errors: DbErrors | None = None,
        forbidden_query: Collection[str] | Unset = UNSET,
        query_coerce: Coerce | None = None,
        renderers: Sequence[Renderer] | Unset = UNSET,
    ) -> ActionDefaults:
        """These defaults with the given options replaced (``label`` names the
        class or group in refusals)."""
        changes: dict[str, object] = {}
        if isinstance(access, Public):
            raise RegistrationError(
                f"{label}: Public(...) is only for actions, not for a class or group"
            )
        if access is None and self.access is not None:
            raise RegistrationError(
                f"{label}: access=None would make the actions that inherit "
                "the default policy public; declare Public('reason') on each "
                "action that is meant to be public"
            )
        if access is not None and not isinstance(access, Unset):
            changes["access"] = access
        self._apply_flag(changes, "atomic", atomic)
        self._apply_flag(changes, "include_in_schema", include_in_schema)
        self._apply_flag(changes, "head", head)
        self._apply_deprecated(changes, deprecated)
        if not isinstance(errors, Unset):
            changes["errors"] = check_errors(errors)
        if not isinstance(tags, Unset):
            changes["tags"] = check_tags(tags)
        if not isinstance(cors, Unset):
            changes["cors"] = check_cors(cors)
        if not isinstance(idempotent, Unset):
            changes["idempotent"] = idempotent
        self._apply_inputs(
            changes, input_errors, db_errors, forbidden_query, query_coerce, renderers
        )
        return replace(self, **changes)  # type: ignore[arg-type]

    @staticmethod
    def _apply_deprecated(
        changes: dict[str, object], deprecated: bool | date | Unset
    ) -> None:
        if not isinstance(deprecated, Unset):
            changes["deprecated"] = check_deprecated(deprecated)

    @staticmethod
    def _apply_inputs(
        changes: dict[str, object],
        input_errors: InputErrors | InputAnswer | None,
        db_errors: DbErrors | None,
        forbidden_query: Collection[str] | Unset,
        query_coerce: Coerce | None,
        renderers: Sequence[Renderer] | Unset,
    ) -> None:
        if input_errors is not None:
            changes["input_errors"] = check_input_errors(input_errors)
        if db_errors is not None:
            changes["db_errors"] = check_db_errors(db_errors)
        if not isinstance(forbidden_query, Unset):
            changes["forbidden_query"] = check_forbidden_query(forbidden_query)
        if query_coerce is not None:
            changes["query_coerce"] = check_query_coerce(query_coerce)
        if not isinstance(renderers, Unset):
            changes["renderers"] = check_renderers(renderers)

    @staticmethod
    def _apply_flag(changes: dict[str, object], name: str, value: bool | Unset) -> None:
        if not isinstance(value, Unset):
            changes[name] = check_flag(name, value)


def merge_defaults(label: str, bases: Iterable[ActionDefaults]) -> ActionDefaults:
    """The defaults of several bases together; two bases that state the same option
    differently are refused, as there is no order to prefer one."""
    unset = ActionDefaults()
    merged = unset
    for base in bases:
        changes: dict[str, object] = {}
        for item in fields(ActionDefaults):
            value, current = getattr(base, item.name), getattr(merged, item.name)
            if value == getattr(unset, item.name):
                continue
            if current != getattr(unset, item.name) and current != value:
                raise RegistrationError(
                    f"{label}: its bases set {item.name}= to different values "
                    f"({current!r} and {value!r})"
                )
            changes[item.name] = value
        merged = replace(merged, **changes)  # type: ignore[arg-type]
    return merged


def _plain_changes(route: Route, defaults: ActionDefaults) -> dict[str, object]:
    """The defaults taken as they are by an action that did not state them."""
    names = ["cors", "include_in_schema", "deprecated"]
    if route.method == "GET" and not (
        route.atomic or route.no_transaction_reason is not None
    ):
        names.append("head")  # only a non-atomic GET inherits HEAD
    return {
        name: getattr(defaults, name)
        for name in names
        if name not in route.explicit and not isinstance(getattr(defaults, name), Unset)
    }


def _default_changes(route: Route, defaults: ActionDefaults) -> dict[str, object]:
    changes: dict[str, object] = {}
    stated = route.explicit
    if defaults.access is not None and "access" not in stated:
        changes["access"] = defaults.access
    if not isinstance(defaults.atomic, Unset) and "atomic" not in stated:
        changes["atomic"] = defaults.atomic and route.method in WRITE_METHODS
    changes.update(_plain_changes(route, defaults))
    if not isinstance(defaults.idempotent, Unset) and "idempotent" not in stated:
        changes["idempotent"] = (
            defaults.idempotent if route.method in WRITE_METHODS else None
        )
    if defaults.errors:
        changes["errors"] = check_errors((*defaults.errors, *route.errors))
    if defaults.tags:
        changes["tags"] = check_tags((*defaults.tags, *route.tags))
    if not isinstance(defaults.renderers, Unset) and "renderers" not in stated:
        changes["renderers"] = defaults.renderers
    changes.update(_input_changes(route, defaults))
    return changes


def _input_changes(route: Route, defaults: ActionDefaults) -> dict[str, object]:
    """The defaults that say how the action reads and refuses its input."""
    changes: dict[str, object] = {}
    if defaults.input_errors is not None and route.input_errors is None:
        changes["input_errors"] = defaults.input_errors
    if defaults.db_errors is not None and route.db_errors is None:
        changes["db_errors"] = defaults.db_errors
    if defaults.query_coerce is not None and route.query_coerce is None:
        changes["query_coerce"] = defaults.query_coerce
    if defaults.forbidden_query:
        changes["forbidden_query"] = check_forbidden_query(
            (*defaults.forbidden_query, *route.forbidden_query)
        )
    return changes


def apply_defaults(route: Route, defaults: ActionDefaults) -> Route:
    """The route with the defaults of its class or group filled in for every
    option the action did not state; the same route when there are none."""
    if defaults == ActionDefaults():
        return route
    changes = _default_changes(route, defaults)
    taken = tuple(k for k, v in changes.items() if getattr(route, k) != v)
    unset = ActionDefaults()
    overrode = tuple(
        k
        for k in (
            "access",
            "atomic",
            "cors",
            "idempotent",
            "include_in_schema",
            "deprecated",
            "head",
            "renderers",
        )
        if k in route.explicit
        and getattr(defaults, k) != getattr(unset, k)
        and getattr(defaults, k) != getattr(route, k)
    )
    changes["inherited"] = (*route.inherited, *taken)
    changes["overrode"] = (*route.overrode, *overrode)
    return replace(route, **changes)  # type: ignore[arg-type]


def _resolve_access(
    access: Access | Public | Unset | None,
) -> tuple[Access | None, bool, str | None]:
    """The policy, whether it was declared, and the reason of a ``Public`` one
    (the policy stays ``None``: runtime and rules branch on that)."""
    if isinstance(access, Unset):
        return None, False, None
    if isinstance(access, Public):
        return None, True, access.reason
    return access, True, None


class RouteDeclaration:
    """Decorator produced by ``@http.get(...)`` and friends.

    Validates the declaration eagerly and attaches the route to the function
    it decorates, returning that function unchanged.
    """

    def __init__(
        self,
        method: str,
        path: str,
        options: Options,
        defaults: ActionDefaults | None = None,
    ) -> None:
        # "" is allowed: it takes the path of the API class or RouteGroup it is in
        if path and not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path!r}")
        if not MIN_STATUS <= options.status <= MAX_STATUS:
            raise ValueError(f"invalid HTTP status {options.status}")
        if not check_flag("check_host", options.check_host) and method != "GET":
            raise ValueError("check_host=False is only for GET actions")
        for name in ("security_headers", "request_id"):
            if not check_flag(name, getattr(options, name)) and method != "GET":
                raise ValueError(f"{name}=False is only for GET actions")
        if not isinstance(options.head, Unset) and method != "GET":
            raise ValueError("head=... is only for GET actions")
        self.method = method
        self.path = path
        self.options = options
        self.defaults = defaults

    def __call__(self, fn: Callable[P, R]) -> Callable[P, R]:
        if hasattr(fn, ROUTE_ATTR):
            raise ValueError(f"{fn.__qualname__} already declares an HTTP route")
        options = self.options
        atomic, no_transaction_reason = _transaction(options.atomic)
        if not isinstance(options.head, Unset):
            head: bool | None = check_flag("head", options.head)
        elif self.method == "GET" and (atomic or no_transaction_reason is not None):
            head = False
        else:
            head = None
        route = Route(
            self.method,
            self.path,
            fn,
            options.status,
            None if isinstance(options.access, Unset) else options.access,
            atomic,
            pagination=options.pagination,
            parsers=(
                DEFAULT_PARSERS
                if options.parsers is None
                else check_parsers(options.parsers)
            ),
            renderers=(
                DEFAULT_RENDERERS
                if options.renderers is None
                else check_renderers(options.renderers)
            ),
            errors=check_errors(rate_limited(options)),
            validate_response=options.validate_response,
            rate_limit=options.rate_limit,
            middleware=_check_middleware(options.middleware),
            cors=None if isinstance(options.cors, Unset) else check_cors(options.cors),
            include_in_schema=(
                True
                if isinstance(options.include_in_schema, Unset)
                else check_flag("include_in_schema", options.include_in_schema)
            ),
            tags=check_tags(options.tags),
            deprecated=(
                False
                if isinstance(options.deprecated, Unset)
                else check_deprecated(options.deprecated)
            ),
            operation_id=check_operation_id(options.operation_id),
            access_explicit=options.access_explicit,
            public_reason=options.public_reason,
            check_host=options.check_host,
            security_headers=options.security_headers,
            request_id=options.request_id,
            idempotent=(
                None if isinstance(options.idempotent, Unset) else options.idempotent
            ),
            explicit=options.explicit,
            validation_mapped=options.validation_mapped,
            no_transaction_reason=no_transaction_reason,
            head=head,
            input_errors=check_input_errors(options.input_errors),
            db_errors=check_db_errors(options.db_errors),
            forbidden_query=check_forbidden_query(options.forbidden_query),
            query_coerce=check_query_coerce(options.query_coerce),
            responses=_check_responses(fn, options),
            on_not_acceptable=check_not_acceptable(options.on_not_acceptable),
            constant=_check_constant(options),
        )
        if self.defaults is not None:
            route = apply_defaults(route, self.defaults)
        setattr(fn, ROUTE_ATTR, route)
        return fn


def _check_constant(options: Options) -> bool:
    """``constant=`` is a flag, and a guarded or wrapped action cannot be one:
    the answer is served without running its guards."""
    if not check_flag("constant", options.constant):
        return False
    if options.rate_limit is not None or options.middleware or options.pagination:
        raise ValueError(
            "constant=True cannot be combined with rate_limit, middleware or pagination"
        )
    return True


def check_flag(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name}=... takes True or False, got {value!r}")
    return value


def check_deprecated(value: object) -> bool | date:
    """``True``, ``False`` or the ``datetime.date`` the action was deprecated on."""
    if isinstance(value, datetime) or not isinstance(value, bool | date):
        raise ValueError(f"deprecated=... takes True, False or a date, got {value!r}")
    return value


def refuse_group_operation_id(label: str, operation_id: object) -> None:
    """An ``operation_id`` names one operation, so a group or class cannot set it."""
    if operation_id is not None:
        raise ValueError(
            f"{label}: operation_id=... names one operation; declare it on each "
            "action instead of on the group or class"
        )


def check_tags(tags: Sequence[str]) -> tuple[str, ...]:
    """The declared OpenAPI tags: non-empty strings, in order, without repeats."""
    if isinstance(tags, str):
        raise ValueError(f"tags=... takes a list of names, not the string {tags!r}")
    found: list[str] = []
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip():
            raise ValueError(f"tags=... takes non-empty strings, got {tag!r}")
        if tag not in found:
            found.append(tag)
    return tuple(found)


def check_operation_id(operation_id: str | None) -> str | None:
    if operation_id is not None and (
        not isinstance(operation_id, str) or not operation_id.strip()
    ):
        raise ValueError(
            f"operation_id=... takes a non-empty string, got {operation_id!r}"
        )
    return operation_id


def _check_middleware(middleware: Sequence[Middleware]) -> tuple[Middleware, ...]:
    if not middleware:
        return ()
    # Local import avoids circular dependency with hinoki.http.__init__.
    from hinoki.http.middleware import check_middleware  # noqa: PLC0415

    return check_middleware(middleware)


def check_cors(cors: Cors | None) -> Cors | None:
    if cors is None:
        return None
    # Local import avoids circular dependency with hinoki.http.__init__.
    from hinoki.http.cors import Cors  # noqa: PLC0415

    if not isinstance(cors, Cors):
        raise ValueError(f"cors=... takes an http.Cors, got {cors!r}")
    return cors


def rate_limited(options: Options) -> Sequence[type[APIError]]:
    """The declared errors; a rate-limited action always documents its 429."""
    if options.rate_limit is None or any(
        isinstance(e, type) and issubclass(e, TooManyRequests) for e in options.errors
    ):
        return options.errors
    return (*options.errors, TooManyRequests)


def check_errors(errors: Sequence[type[APIError]]) -> tuple[type[APIError], ...]:
    """The declared errors, each an ``APIError`` subclass with a 4xx/5xx status."""
    found: list[type[APIError]] = []
    for error in errors:
        if not (isinstance(error, type) and issubclass(error, APIError)):
            raise ValueError(f"errors=... takes APIError subclasses, got {error!r}")
        if not MIN_ERROR_STATUS <= int(error.status) <= MAX_STATUS:
            raise ValueError(f"{error.__name__}.status must be 400 to 599")
        if error not in found:
            found.append(error)
    return tuple(found)


def check_input_errors(value: object) -> InputErrors | None:
    """``value`` as an ``InputErrors``: a plain function is its ``answer``."""
    if value is None or isinstance(value, InputErrors):
        return value
    if callable(value) and not isinstance(value, type):
        return InputErrors(answer=cast("InputAnswer", value))
    raise ValueError(
        f"input_errors=... takes an errors.InputErrors or a function, got {value!r}"
    )


def check_query_coerce(value: object) -> Coerce | None:
    if value is not None and type(value) is not Coerce:
        raise TypeError(f"query_coerce=... takes a Coerce member, got {value!r}")
    return value


def check_forbidden_query(names: Collection[str]) -> tuple[str, ...]:
    """The refused query keys: non-empty strings, in order, without repeats."""
    if isinstance(names, str):
        raise ValueError(
            f"forbidden_query=... takes a list of names, not the string {names!r}"
        )
    for name in names:
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"forbidden_query=... takes non-empty strings, got {name!r}"
            )
    return tuple(dict.fromkeys(names))


def _check_responses(
    fn: Callable[..., object], options: Options
) -> tuple[tuple[int, ResponseSpec], ...]:
    if options.responses is None:
        return ()
    # Local import avoids circular dependency with hinoki.http.__init__.
    from hinoki.http.answer import check_responses  # noqa: PLC0415

    return check_responses(fn.__qualname__, options.status, options.responses)


def get(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    check_host: bool = True,
    security_headers: bool = True,
    request_id: bool = True,
    head: bool | None = None,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
    constant: bool = False,
) -> RouteDeclaration:
    """Declare a GET action. ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show. ``check_host=False``, only for a literal
    path, answers a request whose host is not in ``allowed_hosts`` (a load
    balancer or orchestrator probe); ``Request.host`` is then unchecked.
    ``security_headers=False`` drops ``X-Frame-Options`` and ``Referrer-Policy``
    from this action's answers (``X-Content-Type-Options`` and HSTS stay) and
    ``request_id=False`` drops the request-id header; both are for machine-read
    probes and apply only once the action is chosen. A GET also answers ``HEAD``
    by running the handler; ``head=False`` answers ``HEAD`` 405 instead, for a
    handler that writes or spends something. ``constant=True`` declares that the
    handler takes no arguments and always returns the same JSON value for the
    life of the process: Kiso calls it once at startup and answers every
    request from that snapshot without running Python, other servers call it per
    request. Startup fails when the action cannot be answered that way."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        check_host,
        security_headers,
        request_id,
        head=UNSET if head is None else head,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
        constant=constant,
    )
    return RouteDeclaration("GET", path, options)


def post(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    idempotent: Idempotency | Unset | None = UNSET,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
) -> RouteDeclaration:
    """Declare a POST action. ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        idempotent=idempotent,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
    )
    return RouteDeclaration("POST", path, options)


def put(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    idempotent: Idempotency | Unset | None = UNSET,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
) -> RouteDeclaration:
    """Declare a PUT action. ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        idempotent=idempotent,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
    )
    return RouteDeclaration("PUT", path, options)


def patch(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    idempotent: Idempotency | Unset | None = UNSET,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
) -> RouteDeclaration:
    """Declare a PATCH action. ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        idempotent=idempotent,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
    )
    return RouteDeclaration("PATCH", path, options)


def delete(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    idempotent: Idempotency | Unset | None = UNSET,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
) -> RouteDeclaration:
    """Declare a DELETE action. ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        idempotent=idempotent,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
    )
    return RouteDeclaration("DELETE", path, options)


def query(
    path: str,
    *,
    status: int = 200,
    access: Access | Public | Unset | None = UNSET,
    atomic: bool | NoTransaction | None = None,
    pagination: Pagination | None = None,
    parsers: Sequence[Parser] | None = None,
    renderers: Sequence[Renderer] | None = None,
    errors: Sequence[type[APIError]] = (),
    validate_response: bool = True,
    rate_limit: RateLimitPolicy | None = None,
    middleware: Sequence[Middleware] = (),
    cors: Cors | Unset | None = UNSET,
    include_in_schema: bool | None = None,
    tags: Sequence[str] = (),
    deprecated: bool | date | Unset = UNSET,
    operation_id: str | None = None,
    input_errors: InputErrors | InputAnswer | None = None,
    db_errors: DbErrors | None = None,
    forbidden_query: Collection[str] = (),
    query_coerce: Coerce | None = None,
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None = None,
    on_not_acceptable: NotAcceptableAction | None = None,
) -> RouteDeclaration:
    """Declare a QUERY action: a safe, idempotent request that carries a body
    (a search too large or too structured for a query string). It binds its
    body like POST and is never wrapped in a transaction unless asked.
    ``errors`` lists the ``APIError`` subclasses the
    action may raise; each carries its own status and code, which OpenAPI and the
    MCP tool description then show."""
    resolved_access, access_explicit, public_reason = _resolve_access(access)
    options = Options(
        status,
        resolved_access if access_explicit else UNSET,
        UNSET if atomic is None else atomic,
        pagination,
        parsers,
        renderers,
        errors,
        validate_response,
        rate_limit,
        middleware,
        cors,
        UNSET if include_in_schema is None else include_in_schema,
        tags,
        deprecated,
        operation_id,
        access_explicit,
        public_reason,
        input_errors=input_errors,
        db_errors=db_errors,
        forbidden_query=forbidden_query,
        query_coerce=query_coerce,
        responses=responses,
        on_not_acceptable=on_not_acceptable,
    )
    return RouteDeclaration("QUERY", path, options)


class Mount:
    """Places routes under a path prefix chosen where the application is declared.

        Hinoki(include=[
            health,
            Mount("/tasks", tasks.routes),
            Mount("/billing", billing.routes),
        ])

    The feature keeps paths relative to itself (``/`` and ``/{id}``) and the root
    declaration shows where each feature lives. Items are anything ``include``
    accepts, including lists and other mounts; prefixes join outside in.

    ``error_formatter`` answers the errors raised under the prefix, including an
    unmatched path there, before the application's formatter; ``error_statuses``
    restricts it to those status codes (see ``errors.scoped``). A formatter that
    returns ``None`` leaves the answer to the application's.

    ``excluded_security_headers`` names the security headers (``SecurityHeader``
    values such as ``"x-frame-options"``) the answers of its routes leave out,
    in place of ``security.excluded_headers``; ``()`` sends them all. A nested
    ``Mount`` that names its own replaces it, and ``security.status_exclusions``
    replaces both for the statuses it lists.

    ``input_errors`` (an ``errors.InputErrors``, or a function as its
    ``answer``) answers request validation failures of the routes under it
    that state none of their own, their class's or their group's; a nested
    ``Mount`` that states one replaces it.
    """

    def __init__(
        self,
        prefix: str,
        *items: object,
        implicit_head: bool | None = None,
        error_formatter: ErrorFormatter | None = None,
        error_statuses: Collection[int] | None = None,
        excluded_security_headers: Collection[SecurityHeader | str] | None = None,
        input_errors: InputErrors | InputAnswer | None = None,
        db_errors: DbErrors | None = None,
    ) -> None:
        if not prefix.startswith("/") or prefix.endswith("/") or prefix == "":
            raise ValueError("a mount prefix starts with '/' and does not end with one")
        if not items:
            raise ValueError("a Mount needs at least one item")
        self.prefix = prefix
        self.items = items
        self.implicit_head: bool | None = (
            None
            if implicit_head is None
            else check_flag("implicit_head", implicit_head)
        )
        checked = checked_formatter(error_formatter)
        if error_statuses is not None and checked is None:
            raise ValueError("error_statuses needs an error_formatter")
        if checked is not None and error_statuses is not None:
            checked = scoped(checked, error_statuses)
        # Answers errors under the full prefix; ``None`` leaves them to the app.
        self.error_formatter: ErrorFormatter | None = checked
        self.excluded_security_headers: tuple[SecurityHeader, ...] | None = (
            None
            if excluded_security_headers is None
            else security_headers_of(
                excluded_security_headers, "excluded_security_headers"
            )
        )
        self.input_errors: InputErrors | None = check_input_errors(input_errors)
        self.db_errors: DbErrors | None = check_db_errors(db_errors)


class GroupActionOptions(TypedDict, total=False):
    """Typed keyword options accepted by ``RouteGroup`` action decorators."""

    status: int
    access: Access | Public | None
    atomic: bool | NoTransaction | None
    pagination: Pagination | None
    parsers: Sequence[Parser] | None
    renderers: Sequence[Renderer] | None
    errors: Sequence[type[APIError]]
    validate_response: bool
    rate_limit: RateLimitPolicy | None
    middleware: Sequence[Middleware]
    cors: Cors | None
    include_in_schema: bool
    tags: Sequence[str]
    deprecated: bool | date
    operation_id: str | None
    check_host: bool  # GET actions only
    security_headers: bool  # GET actions only
    request_id: bool  # GET actions only
    idempotent: Idempotency | None
    head: bool | None  # GET actions only
    input_errors: InputErrors | InputAnswer | None
    db_errors: DbErrors | None
    forbidden_query: Collection[str]
    query_coerce: Coerce | None
    responses: Mapping[int, type[Schema] | ResponseSpec | None] | None
    on_not_acceptable: NotAcceptableAction | None


class RouteGroup:
    """A function-based route group with a shared path prefix and defaults.

    Decorated functions belong to this group and the group can be included once
    in a ``Hinoki`` application. Use ``API`` for class-based resources.

        tasks = RouteGroup("/tasks", access=member_only, atomic=True,
                           errors=(NotFound,))

        @tasks.get("/")                      # GET /tasks
        async def listing(...): ...

        @tasks.post("/", status=201)         # POST /tasks, atomic=True
        async def create(...): ...

        @tasks.get("/health", access=None)   # public on purpose, overriding the group

    ``prefix`` is prepended to every path (``"/"`` means the prefix itself),
    ``access`` is the default policy (pass ``access=None`` on an action to make it
    public), ``atomic=True`` makes POST/PUT/PATCH/DELETE transactional unless the
    action says ``atomic=False``, ``errors`` are added to each action's own and
    ``cors`` is the default ``http.Cors`` (``cors=None`` on an action keeps the
    application's policy). ``include_in_schema=False`` leaves every action out of
    the OpenAPI document unless it says ``include_in_schema=True``, and ``tags`` come
    before the tags of each action. ``deprecated`` (``True``, ``False`` or a
    ``datetime.date``) is the default of the actions that do not state their own.
    ``operation_id`` is refused: one value cannot name several actions, so each
    action declares its own. ``head=False`` stops every GET of the group
    from answering ``HEAD`` unless it says ``head=True``. ``input_errors`` (an
    ``errors.InputErrors``, or a function as its ``answer``) answers request
    validation failures of every action that does not state its own,
    ``forbidden_query`` keys are added to each action's own, and
    ``query_coerce=Coerce.LAX`` reads the bare scalar query parameters of every
    action that does not state its own the way a lax ``Schema`` would.
    The result is an ordinary action: rules, OpenAPI and the MCP see no difference.
    """

    def __init__(
        self,
        prefix: str = "",
        *,
        access: Access | None = None,
        atomic: bool = False,
        errors: Sequence[type[APIError]] = (),
        cors: Cors | None = None,
        include_in_schema: bool = True,
        tags: Sequence[str] = (),
        deprecated: bool | date | Unset = UNSET,
        operation_id: None = None,
        idempotent: Idempotency | Unset | None = UNSET,
        head: bool | None = None,
        input_errors: InputErrors | InputAnswer | None = None,
        db_errors: DbErrors | None = None,
        forbidden_query: Collection[str] = (),
        query_coerce: Coerce | None = None,
        renderers: Sequence[Renderer] | Unset = UNSET,
    ) -> None:
        refuse_group_operation_id(f"RouteGroup({prefix or '/'!r})", operation_id)
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError("a prefix starts with '/' and does not end with one")
        self.prefix = prefix
        self.defaults = ActionDefaults().updated(
            f"RouteGroup({prefix or '/'!r})",
            access=access,
            atomic=atomic,
            errors=errors,
            tags=tags,
            cors=cors,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
            idempotent=idempotent,
            head=UNSET if head is None else head,
            input_errors=input_errors,
            db_errors=db_errors,
            forbidden_query=forbidden_query,
            query_coerce=query_coerce,
            renderers=renderers,
        )
        self.access = access
        self.atomic = atomic
        self.errors = self.defaults.errors
        self.cors = check_cors(cors)
        self.include_in_schema = include_in_schema
        self.tags = self.defaults.tags
        self._handlers: list[Callable[..., object]] = []
        self._websockets: list[Callable[..., Any]] = []
        self._included = False

    @property
    def handlers(self) -> tuple[Callable[..., object], ...]:
        """The decorated HTTP handlers in declaration order."""
        return tuple(self._handlers)

    @property
    def websockets(self) -> tuple[Callable[..., Any], ...]:
        """The decorated WebSocket handlers in declaration order."""
        return tuple(self._websockets)

    def _include(self) -> None:
        self._included = True

    def _decorate(
        self, declaration: RouteDeclaration, fn: Callable[P, R]
    ) -> Callable[P, R]:
        if self._included:
            raise RuntimeError("a RouteGroup cannot change after it is included")
        decorated = declaration(fn)
        self._handlers.append(decorated)
        return decorated

    def declare(
        self, method: str, path: str, options: dict[str, Any]
    ) -> RouteDeclaration:
        if path and not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path!r}")
        full = (self.prefix or "/") if path == "/" else self.prefix + path
        access = options.pop("access", UNSET)
        atomic = options.pop("atomic", None)
        head = options.pop("head", None)
        resolved, _, public_reason = _resolve_access(access)
        chosen = Options(
            status=options.pop("status", 200),
            access=UNSET if isinstance(access, Unset) else resolved,
            atomic=UNSET if atomic is None else atomic,
            pagination=options.pop("pagination", None),
            parsers=options.pop("parsers", None),
            renderers=options.pop("renderers", None),
            errors=tuple(options.pop("errors", ())),
            validate_response=options.pop("validate_response", True),
            rate_limit=options.pop("rate_limit", None),
            middleware=options.pop("middleware", ()),
            cors=options.pop("cors", UNSET),
            include_in_schema=options.pop("include_in_schema", UNSET),
            tags=tuple(options.pop("tags", ())),
            deprecated=options.pop("deprecated", UNSET),
            operation_id=options.pop("operation_id", None),
            access_explicit=not isinstance(access, Unset),
            public_reason=public_reason,
            check_host=options.pop("check_host", True),
            security_headers=options.pop("security_headers", True),
            request_id=options.pop("request_id", True),
            idempotent=options.pop("idempotent", UNSET),
            head=UNSET if head is None else head,
            input_errors=options.pop("input_errors", None),
            db_errors=options.pop("db_errors", None),
            forbidden_query=options.pop("forbidden_query", ()),
            query_coerce=options.pop("query_coerce", None),
            responses=options.pop("responses", None),
            on_not_acceptable=options.pop("on_not_acceptable", None),
        )
        if options:
            raise TypeError(f"unknown action options {sorted(options)}")
        return RouteDeclaration(method, full, chosen, self.defaults)

    def get(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("GET", path, dict(options)))

    def post(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("POST", path, dict(options)))

    def put(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("PUT", path, dict(options)))

    def patch(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("PATCH", path, dict(options)))

    def delete(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("DELETE", path, dict(options)))

    def query(
        self, path: str, **options: Unpack[GroupActionOptions]
    ) -> _GroupRouteDeclaration:
        return _GroupRouteDeclaration(self, self.declare("QUERY", path, dict(options)))

    def websocket(
        self,
        path: str,
        *,
        access: Access | Unset | None = UNSET,
        message: type[Schema] | None = None,
        reply: type[Schema] | None = None,
        subprotocols: Sequence[str] | Mapping[str, Access | None] = (),
        origins: Sequence[str] = (),
        max_message_bytes: int | None = None,
        idle_timeout: float | None = None,
    ) -> Callable[
        [Callable[P, Coroutine[Any, Any, R]]], Callable[P, Coroutine[Any, Any, R]]
    ]:
        """Declare a WebSocket action in this group, inheriting prefix and access."""
        if not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path!r}")
        full = (self.prefix or "/") if path == "/" else self.prefix + path
        inherited_access: Access | Unset | None = (
            UNSET
            if isinstance(access, Unset) and self.access is None
            else (self.access if isinstance(access, Unset) else access)
        )
        # Local import: websocket.py imports routing helpers.
        from hinoki.websocket import websocket as declare_ws  # noqa: PLC0415

        decorator = declare_ws(
            full,
            access=inherited_access,
            message=message,
            reply=reply,
            subprotocols=subprotocols,
            origins=origins,
            max_message_bytes=max_message_bytes,
            idle_timeout=idle_timeout,
        )

        def attach(
            fn: Callable[P, Coroutine[Any, Any, R]],
        ) -> Callable[P, Coroutine[Any, Any, R]]:
            if self._included:
                raise RuntimeError("a RouteGroup cannot change after it is included")
            decorated = decorator(fn)
            self._websockets.append(decorated)
            return decorated

        return attach


class _GroupRouteDeclaration:
    """Attach a group's route metadata and retain the handler for inclusion."""

    def __init__(self, group: RouteGroup, declaration: RouteDeclaration) -> None:
        self.group = group
        self.declaration = declaration

    def __call__(self, fn: Callable[P, R]) -> Callable[P, R]:
        return self.group._decorate(self.declaration, fn)


@dataclass(frozen=True, slots=True)
class Found:
    """The router matched an action."""

    action: int
    params: dict[str, str]


@dataclass(frozen=True, slots=True)
class MethodNotAllowed:
    """The path exists, but not for this method."""

    allowed: list[str]


def refuse_tail_paths(routes: Iterable[Route | WebSocketRoute]) -> None:
    """A ``{*name}`` tail segment is reserved for ``http.Static`` and the
    framework's theme asset routes. Checked where routes reach the
    application, after every prefix has been joined."""
    for route in routes:
        if TAIL_MARK in route.path and not (
            getattr(route.handler, STATIC_ATTR, False)
            or getattr(route.handler, THEME_ASSETS_ATTR, False)
        ):
            raise RegistrationError(
                f"{route.name}: {route.path} uses a {{*...}} segment; tail "
                "segments are reserved for http.Static"
            )


# Set on a generated handler: the ``file:line`` of the application's declaration.
DECLARED_AT = "hinoki_declared_at"
# Set on a generated action to the action itself, so a function that copies its
# attributes (``functools.wraps``) is not taken for it: it may be run again.
REPEATABLE = "hinoki_repeatable"


def declared_at(target: object) -> str:
    """``file:line`` where ``target`` was declared, else its qualified name."""
    written = getattr(target, DECLARED_AT, "")
    if written:
        path, _, number = written.rpartition(":")
        with contextlib.suppress(ValueError):  # another drive on Windows
            path = os.path.relpath(path)
        return f"{path}:{number}"
    try:
        source = cast("Callable[..., object]", target)
        path = inspect.getsourcefile(source)
        line = inspect.getsourcelines(source)[1]
    except (OSError, TypeError):
        return getattr(target, "__qualname__", repr(target))
    if path is None:
        return getattr(target, "__qualname__", repr(target))
    with contextlib.suppress(ValueError):
        path = os.path.relpath(path)
    return f"{path}:{line}"


def refuse_static_overlap(
    routes: Sequence[Route], websockets: Sequence[WebSocketRoute] = ()
) -> None:
    """The prefix of an ``http.Static`` mount belongs to it: no other route may
    be the prefix itself or lie below it, whichever was included first."""
    mounts = [
        (route.path[: route.path.rindex("/")], route)
        for route in routes
        if getattr(route.handler, STATIC_ATTR, False)
    ]
    refuse_twice_declared_statics(mounts)
    everything: list[Route | WebSocketRoute] = [*routes, *websockets]
    for prefix, mount in mounts:
        static = getattr(mount.handler, STATIC_ATTR)
        mount_desc = static_origin(static)
        for other in everything:
            if other is mount:
                continue
            if other.path == prefix or other.path.startswith(prefix + "/"):
                kind = (
                    f"{other.method} {other.path}"
                    if isinstance(other, Route)
                    else f"WebSocket {other.path}"
                )
                loc = declared_at(other.handler)
                raise RegistrationError(
                    f"{other.name}: {kind} (declared at {loc}) is inside the "
                    f"http.Static mount at {prefix} ({mount_desc}); that prefix "
                    f"belongs to the mount — move the route outside {prefix} or "
                    "change the http.Static prefix"
                )


def refuse_twice_declared_statics(mounts: Sequence[tuple[str, Route]]) -> None:
    """Two ``http.Static`` mounts at one prefix, wherever each was declared."""
    owners: dict[str, object] = {}
    for prefix, mount in mounts:
        static = getattr(mount.handler, STATIC_ATTR)
        first = owners.setdefault(prefix, static)
        if first is not static:
            where = " and ".join(static_origin(found) for found in (first, static))
            raise RegistrationError(
                f"the http.Static prefix {prefix} is declared twice ({where}); "
                "declare each prefix once — remove one http.Static mount or "
                "give one a distinct prefix or Mount"
            )


def static_origin(static: object) -> str:
    """``http.Static(...)`` and where it was declared, for an error message."""
    origin = getattr(static, "origin", "")
    return f"{static!r} from {origin}" if origin else f"{static!r} in Python"


def route_of(obj: object) -> Route | None:
    if not callable(obj):
        return None
    found = getattr(obj, ROUTE_ATTR, None)
    if not isinstance(found, Route):
        return None
    # functools.wraps copies route metadata, but the stored declaration still
    # points at the original function. Dispatch through the final wrapper.
    return found if found.handler is obj else replace(found, handler=obj)


class ExposesRoutes(Protocol):
    """An object that serves its routes through ``api()``, such as the admin."""

    def api(self) -> type[API]: ...


type Includable = (
    type[API]
    | Callable[..., object]
    | RouteGroup
    | Mount
    | ExposesRoutes
    | Sequence[Includable]
)
"""What ``Hinoki(include=[...])`` and ``app.include(...)`` accept: an ``API`` class,
a decorated function, a ``RouteGroup``, a ``Mount``, an object with ``api()`` (the
admin) or a list or tuple of those."""
