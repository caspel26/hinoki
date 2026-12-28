"""Every public error type: HTTP-facing ``APIError`` subclasses, the registry that
translates other exceptions, and the framework's own failures.

Use it as a namespace: ``from hinoki import errors`` then ``errors.NotFound``.
"""

from __future__ import annotations

import copyreg
import importlib
import inspect
import itertools
import keyword
import pickle
import re
import sys
import types
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast
from weakref import WeakValueDictionary

from hinoki.core import UniqueViolation, encode_json
from hinoki.runtime.endings import handler_error
from hinoki.settings import CookieFormat

if TYPE_CHECKING:
    from hinoki.http.response import Response
    from hinoki.renderers import JSONRenderer
    from hinoki.schema.base import Schema


class RegistrationError(Exception):
    """Invalid or conflicting declarations, raised before the app serves."""


class ModuleGraphError(RegistrationError):
    """Missing dependency, dependency cycle or duplicate module name."""


class EventRegistrationError(RegistrationError):
    """An event handler is untyped, mistyped, in the wrong phase or over a limit."""


class EventError(Exception):
    """An event could not be delivered: a handler timed out, the nesting limit
    was reached, or the event needs a transaction that is not open."""


class EventTimeout(EventError):
    """A handler ran longer than ``events.handler_timeout``."""


STARTUP_HOOK = "on_startup:"


class StartupError(Exception):
    """A module or a startup hook failed. Carries its name (``module``; a hook
    is ``on_startup:<function>``), never settings values."""

    def __init__(
        self, module: str, cause: BaseException, *, detail: str | None = None
    ) -> None:
        what = (
            f"startup hook {module.removeprefix(STARTUP_HOOK)!r}"
            if module.startswith(STARTUP_HOOK)
            else f"module {module!r}"
        )
        message = f"{what} failed to start: {type(cause).__name__}"
        if detail is not None:
            message = f"{message}: {detail}"
        super().__init__(message)
        self.module = module
        self.cause = cause


class ShutdownError(Exception):
    """One or more cleanup steps failed; every step was still attempted."""

    def __init__(self, causes: list[BaseException]) -> None:
        names = ", ".join(type(c).__name__ for c in causes)
        super().__init__(f"shutdown finished with errors: {names}")
        self.causes = causes


PATH_PART = re.compile(r"\[(\d+)\]|([^.\[\]]+)")


def loc_of(path: str) -> tuple[str | int, ...]:
    """``"items[1].name"`` as ``("items", 1, "name")``. A key that holds a dot
    or a bracket splits like a path: use ``ErrorDetail.loc`` when that matters."""
    return tuple(
        int(index) if index else name for index, name in PATH_PART.findall(path)
    )


@dataclass(frozen=True, slots=True)
class ErrorDetail:
    """One validation problem: where, a stable code, and a readable message.

    The remaining fields are structured data for an ``error_formatter``; the
    default response body carries only ``path``, ``code`` and ``message``. None
    of them holds the rejected input.

    - ``expected``: the declared type for code ``"type"`` (``"int"``,
      ``"float"``, ``"bool"``, ``"str"``, ``"uuid"``, ``"object"``, ``"array"``).
    - ``got``: the JSON kind received (``"string"``, ``"number"``, ``"bool"``,
      ``"null"``, ``"object"``, ``"array"``).
    - ``ctx``: the limit a bound broke, ``{"ge": 1}`` or ``{"max_length": 50}``.
    - ``loc``: the source, the parameter and the path, ``("body", "payload",
      "count")``; empty when the problem was not raised by request binding.
    """

    path: str
    code: str
    message: str
    expected: str | None = None
    got: str | None = None
    ctx: Mapping[str, object] | None = field(default=None, hash=False)
    loc: tuple[str | int, ...] = ()

    def within(self, prefix: str) -> ErrorDetail:
        """The same problem with ``prefix`` in front of its ``path``."""
        if not prefix:
            return self
        return replace(self, path=f"{prefix}.{self.path}" if self.path else prefix)

    def under(self, name: str, source: str | None = None) -> ErrorDetail:
        """The same problem inside the request parameter ``name``: ``path``
        gains the prefix and ``loc`` starts with ``source`` and ``name``."""
        located = (*((source,) if source else ()), name, *loc_of(self.path))
        return replace(
            self,
            path=f"{name}.{self.path}" if self.path else name,
            loc=located,
        )


class ValidationError(Exception):
    """Input does not match a schema. ``details`` lists every problem found."""

    def __init__(self, details: list[ErrorDetail]) -> None:
        super().__init__(f"{len(details)} validation error(s)")
        self.details = details


class InvalidBody(Exception):
    """The request body cannot be used at all (wrong media type, bad JSON)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ModelError(Exception):
    """Base class for ORM errors that make sense without HTTP."""


class ObjectNotFound(ModelError):
    """A query that must return one row returned none. Each model has its own
    subclass as ``Model.NotFound``; HTTP maps it to 404."""


class MultipleObjectsReturned(ModelError):
    """A single-row query or relation returned more than one row."""


class FieldError(ModelError, ValueError):
    """A query or write names a field the model does not have."""


class ModelValidationError(ValidationError, ModelError):
    """One or more Model field values failed before a database write."""


class UnknownLinkTarget(ModelValidationError):
    """Ids given to a many-to-many ``add`` or ``set`` do not name a row the
    caller may link: they do not exist or are out of scope, and the error says
    neither which nor why. Nothing was written."""

    def __init__(self, name: str, count: int) -> None:
        super().__init__(
            [ErrorDetail(name, "unknown_reference", "contains ids that do not exist")]
        )
        self.count = count


class LinkLimitExceeded(ModelValidationError):
    """A many-to-many relation would hold more links than its ``max_items``,
    or one call named more ids than that. Nothing was written."""

    def __init__(self, name: str, limit: int) -> None:
        super().__init__(
            [ErrorDetail(name, "too_many_links", f"at most {limit} links")]
        )
        self.limit = limit


class OwnerOutOfScope(ModelError):
    """A link write waited for its owner row's lock and the row then no longer
    met the conditions the caller passed (``owner_within``): generated CRUD
    answers it like any write that lost a race. A deleted owner is
    ``Model.NotFound`` instead."""


class StoredLinksOverLimit(ModelError):
    """The stored links of a many-to-many relation exceed its ``max_items``:
    the data broke the bound, which is a server fault, not bad input."""

    def __init__(self, name: str, limit: int) -> None:
        super().__init__(f"{name} holds more than {limit} stored links")
        self.limit = limit


class RelationNotLoaded(ModelError, AttributeError):
    """A relation was read that the query did not load. Relations are never
    fetched lazily; name them in ``select_related`` or ``prefetch_related``."""


class ProtectedError(ModelError):
    """A row still references the one being deleted through a ``RESTRICT``,
    ``NO_ACTION`` or ``PROTECT`` python-enforced foreign key. Nothing was
    deleted."""


class CascadeTooLarge(ModelError):
    """A python-enforced delete would touch more rows than its bound
    (``__max_cascade_rows__``, ``MAX_CASCADE_ROWS`` by default) or follow more
    than ``MAX_CASCADE_DEPTH`` levels. Nothing was deleted."""


class MigrationError(Exception):
    """A migration cannot be planned, verified or applied."""


class DestructiveMigration(MigrationError):
    """The plan loses data or may fail on existing rows and was not allowed."""


class APIError(Exception):
    """An error with a public HTTP representation.

    Subclasses set ``status``, ``code`` and ``message``; an instance may
    override them, which is how a handler answers with a status of its own:
    ``APIError("Card declined", status=402, code="card_declined")``.
    ``details`` is public data, never internal state. A subclass that sets
    ``details_schema`` to a ``Schema`` types it: ``details`` then takes instances
    of that schema (one, or a list of them) and the OpenAPI document describes
    them.

    ``commit=True`` (or a ``commit = True`` class attribute) makes the
    outermost ``atomic`` scope the error leaves commit its writes instead of
    rolling them back, then the error is answered as usual: "delete the expired
    session, then answer 401".
    """

    status: int = HTTPStatus.INTERNAL_SERVER_ERROR
    code: str = "internal_error"
    message: str = "Internal server error."
    commit: bool = False
    details_schema: ClassVar[type[Schema] | None] = None
    datetime_utc: ClassVar[Literal["+00:00", "Z"] | None] = None
    datetime_precision: ClassVar[Literal["us", "ms"] | None] = None
    _detail_items: tuple[Schema, ...] | None = None

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        checked_details_schema(cls.details_schema)
        checked_datetime_wire(cls.datetime_utc, cls.datetime_precision)

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status: int | None = None,
        details: (
            Schema
            | Sequence[Schema]
            | list[Any]
            | tuple[Any, ...]
            | Mapping[str, Any]
            | None
        ) = None,
        headers: dict[str, str] | None = None,
        commit: bool | None = None,
    ) -> None:
        super().__init__(message or self.message)
        if commit is not None:
            if not isinstance(commit, bool):
                raise TypeError("commit must be a bool")
            self.commit = commit
        self.message = message or type(self).message
        self.status = status or type(self).status
        self.code = code or type(self).code
        self.details: list[Any] | tuple[Any, ...] | Mapping[str, Any] | None = (
            normalized_details(type(self).details_schema, details)
        )
        self._detail_items: tuple[Schema, ...] | None = _detail_items(
            type(self).details_schema, details
        )
        self.headers = headers or {}


def _detail_items(
    schema: type[Schema] | None, details: Any
) -> tuple[Schema, ...] | None:
    if schema is None or details is None:
        return None
    return tuple(_items(details))


def checked_datetime_wire(datetime_utc: object, datetime_precision: object) -> None:
    """``ValueError`` unless ``datetime_utc`` and ``datetime_precision`` are
    ``None`` or a supported wire mode."""
    if datetime_utc is not None and datetime_utc not in ("+00:00", "Z"):
        raise ValueError(
            f"datetime_utc must be one of ('+00:00', 'Z'), got {datetime_utc!r}"
        )
    if datetime_precision is not None and datetime_precision not in ("us", "ms"):
        msg = (
            "datetime_precision must be one of ('us', 'ms'), "
            f"got {datetime_precision!r}"
        )
        raise ValueError(msg)


def checked_details_schema(schema: object) -> None:
    """``TypeError`` unless ``schema`` is ``None`` or a ``Schema`` subclass."""
    if schema is None:
        return
    # Local import avoids a circular dependency: hinoki.schema imports this module.
    from hinoki.schema.base import Schema  # noqa: PLC0415

    if not (isinstance(schema, type) and issubclass(schema, Schema)):
        raise TypeError(f"details_schema must be a Schema subclass, not {schema!r}")


def _items(details: Any) -> list[Any] | tuple[Any, ...]:
    return details if isinstance(details, list | tuple) else [details]


def is_schema_instance(value: object) -> bool:
    # Local import avoids a circular dependency: hinoki.schema imports this module.
    from hinoki.schema.base import Schema  # noqa: PLC0415

    return isinstance(value, Schema)


def normalized_details(
    schema: type[Schema] | None, details: Any
) -> list[Any] | tuple[Any, ...] | Mapping[str, Any] | None:
    """The ``details`` an ``APIError`` carries. Without a ``details_schema`` they
    are taken as given. With one, ``None``, an instance or a list or tuple of
    instances of exactly that schema are accepted and dumped; anything else is a
    ``TypeError`` (a subclass could add fields the OpenAPI document omits). A
    dump that fails, or whose result the JSON encoder refuses (an object in a
    ``dict[str, Any]`` field), is a ``TypeError`` too: the action answers 500,
    never a client 422."""
    if details is None:
        return None
    if schema is None:
        if any(is_schema_instance(item) for item in _items(details)):
            raise TypeError(
                "details holds a Schema instance, but this error class has no "
                "details_schema: set one, or pass plain dicts"
            )
        return cast("list[Any] | tuple[Any, ...] | Mapping[str, Any]", details)
    items = _items(details)
    if any(type(item) is not schema for item in items):
        raise TypeError(
            f"details must be {schema.__name__} instances, or a list of them"
        )
    try:
        dumped = [item.dump() for item in items]
        encode_json(dumped)
    except Exception as exc:  # a ValidationError here must not become a 422
        raise TypeError(
            f"details of {schema.__name__} cannot be written as JSON: {exc}"
        ) from exc
    return dumped


class BadRequest(APIError):
    status = HTTPStatus.BAD_REQUEST
    code = "bad_request"
    message = "The request is invalid."


class Unauthorized(APIError):
    status = HTTPStatus.UNAUTHORIZED
    code = "unauthorized"
    message = "Authentication is required."


class Forbidden(APIError):
    status = HTTPStatus.FORBIDDEN
    code = "forbidden"
    message = "You are not allowed to do this."


class UnknownUser(Forbidden):
    """A verified credential whose caller has no user in this application."""

    code = "unknown_user"
    message = "No user of this application matches the credential."


class NotFound(APIError):
    status = HTTPStatus.NOT_FOUND
    code = "not_found"
    message = "Not found."


class Conflict(APIError):
    status = HTTPStatus.CONFLICT
    code = "conflict"
    message = "The request conflicts with the current state."


MIN_ERROR_STATUS, MAX_ERROR_STATUS = 400, 599
MAX_RETRY_AFTER = 86_400  # seconds: a day is the longest wait a client is told


class TooManyRequests(APIError):
    """The one error a ``rate_limit`` policy may raise to refuse a request.

    ``retry_after`` is a whole number of seconds from 1 to 86,400, sent as
    ``Retry-After``; anything else is refused when the error is created."""

    status = HTTPStatus.TOO_MANY_REQUESTS
    code = "rate_limited"
    message = "Too many requests."

    def __init__(
        self, retry_after: int, message: str | None = None, *, code: str | None = None
    ) -> None:
        if type(retry_after) is not int or not 1 <= retry_after <= MAX_RETRY_AFTER:
            raise ValueError(
                f"retry_after must be whole seconds from 1 to {MAX_RETRY_AFTER}"
            )
        super().__init__(message, code=code, headers={"retry-after": str(retry_after)})
        self.retry_after = retry_after


Handler = Callable[[Any], APIError | Awaitable[APIError]]


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    """A framework or application error ready to be formatted into an HTTP response.

    Contract for request context fields:

    - ``method``: HTTP method (e.g. ``"GET"``), or ``""`` for startup/transport-level
      early answers without a matched request context.
    - ``path``: raw requested path (e.g. ``"/items/42"``).
    - ``route``: registered route template (e.g. ``"/items/{item_id}"``), including
      on a routed ``405`` (the matched path's template), or ``None`` before routing
      or when no route matched (unmatched ``404``, startup probe ``405``).
    - ``query``: raw query string without a leading ``?``. May contain user-supplied
      values and is never emitted automatically in default error responses or logs.
    - ``allowed_methods``: allowed HTTP methods on ``405`` responses (from the
      router's ``Allow`` header), or ``()`` otherwise.
    - ``problems``: the structured validation problems of a validation answer (the
      same entries as ``details``, with ``expected``, ``got``, ``ctx`` and ``loc``),
      or ``()`` for every other answer. A generated CRUD resource that remaps
      validation (``crud(errors=CrudErrors(validation=...))``) answers another
      status; ``problems`` is still filled and ``exc`` is the original
      ``ValidationError``, so a formatter should branch on ``problems``, not on 422.
    - ``error``: the ``APIError`` being answered, or ``None``. It is set whenever an
      ``APIError`` is answered: one a handler raised, one an ``app.error_handler``
      returned, a built-in translation (``NotFound``, ``Conflict``...), the
      ``Unauthorized`` and ``Forbidden`` that access policies raise (also the ones
      answered before the handler runs) and a generated CRUD mapping. It is
      ``None`` for the framework's own bodies (validation, unmatched routes,
      ``405``, body limits, ``internal_error``). ``exc`` stays the original
      exception, which differs from ``error`` after a translation.
    """

    status: int
    code: str
    message: str | None = None
    details: list[dict[str, Any]] | None = None
    request_id: str = ""
    headers: tuple[tuple[str, str], ...] = ()
    exc: Exception | None = None
    method: str = ""
    path: str = ""
    route: str | None = None
    query: str = ""
    allowed_methods: tuple[str, ...] = ()
    problems: tuple[ErrorDetail, ...] = ()
    error: APIError | None = None


ErrorFormatter = Callable[[ErrorEvent], "Response | None"]


class WireFormatter:
    """The error formatter an application with non-default JSON response settings
    hands to the runtime: it answers with the application's own formatter (if
    any) and carries the renderer that writes the default error body."""

    __slots__ = ("inner", "renderer")

    def __init__(self, inner: ErrorFormatter | None, renderer: JSONRenderer) -> None:
        self.inner = inner
        self.renderer = renderer

    def __call__(self, event: ErrorEvent) -> Response | None:
        return None if self.inner is None else self.inner(event)


class CookieFormatter:
    """Apply the application's cookie wire form to a custom error response."""

    def __init__(self, inner: ErrorFormatter, cookie_format: CookieFormat) -> None:
        self.inner = inner
        self.cookie_format = cookie_format

    def __call__(self, event: ErrorEvent) -> Response | None:
        response = self.inner(event)
        if response is None:
            return None
        # Local import avoids a cycle through response validation.
        from hinoki.http.response import Response as HandlerResponse  # noqa: PLC0415

        if not isinstance(response, HandlerResponse):
            return response
        return HandlerResponse.raw(
            response.status, response.body, response.headers_in(self.cookie_format)
        )


def is_wire_only(formatter: object) -> bool:
    """Whether ``formatter`` only carries the JSON response settings: the
    application wrote no formatter of its own."""
    return isinstance(formatter, WireFormatter) and formatter.inner is None


class ScopedFormatter:
    """An ``ErrorFormatter`` restricted to a fixed set of HTTP status codes."""

    __slots__ = ("inner", "statuses")

    def __init__(self, inner: ErrorFormatter, statuses: frozenset[int]) -> None:
        self.inner = inner
        self.statuses = statuses

    def __call__(self, event: ErrorEvent) -> Response | None:
        if event.status not in self.statuses:
            return None
        return self.inner(event)


class MountFormatter:
    """The formatters of ``Mount(error_formatter=...)`` placed in front of the
    application's formatter: the one of the longest prefix that holds the request
    path answers first, and a ``None`` answer falls through to the application's."""

    __slots__ = ("base", "mounts")

    def __init__(
        self,
        base: ErrorFormatter | None,
        mounts: Sequence[tuple[str, ErrorFormatter]],
    ) -> None:
        self.base = base
        self.mounts = tuple(sorted(mounts, key=lambda mount: -len(mount[0])))

    def __call__(self, event: ErrorEvent) -> Response | None:
        path = event.path
        for prefix, formatter in self.mounts:
            if path == prefix or path.startswith(prefix + "/"):
                answer = formatter(event)
                if answer is not None:
                    return answer
        return None if self.base is None else self.base(event)

    def statuses(self) -> frozenset[int] | None:
        """The statuses the formatters can reshape, ``None`` if one is unscoped."""
        found: set[int] = set()
        for formatter in (*(f for _, f in self.mounts), self.base):
            scope = formatter_statuses(formatter)
            if scope is None:
                return None
            found |= scope
        return frozenset(found)


_MIN_HTTP_STATUS = 100
_MAX_HTTP_STATUS = 599


def _checked_statuses(statuses: Collection[int]) -> frozenset[int]:
    if isinstance(statuses, (str, bytes)) or not isinstance(statuses, Collection):
        raise TypeError("statuses must be a collection of HTTP status codes")
    parsed: list[int] = []
    for code in statuses:
        if (
            isinstance(code, bool)
            or not isinstance(code, int)
            or not (_MIN_HTTP_STATUS <= code <= _MAX_HTTP_STATUS)
        ):
            raise ValueError(
                f"status code must be an integer from 100 to 599, got {code!r}"
            )
        parsed.append(int(code))
    if not parsed:
        raise ValueError("statuses must not be empty")
    return frozenset(parsed)


def scoped(formatter: ErrorFormatter, statuses: Collection[int]) -> ErrorFormatter:
    """Wrap ``formatter`` so it runs only for ``statuses`` and returns ``None``
    for every other status.

    Kiso uses the declared status set to keep generated CRUD routes, static
    mounts and unmatched answers on the native lane when their statuses are
    outside the scope.
    """
    checked = checked_formatter(formatter)
    if checked is None:
        raise TypeError("error_formatter must be a synchronous function of ErrorEvent")
    return ScopedFormatter(checked, _checked_statuses(statuses))


def _narrowed(
    scope: frozenset[int] | None, inner: frozenset[int] | None
) -> frozenset[int] | None:
    if inner is None:
        return scope
    return inner if scope is None else scope & inner


def formatter_statuses(formatter: object) -> frozenset[int] | None:
    """The HTTP status codes ``formatter`` can reshape, or ``None`` if unscoped.

    Returns an empty ``frozenset`` when no application formatter is set (``None``
    or a wire-only ``WireFormatter``). Unwraps ``WireFormatter``,
    ``CookieFormatter``, ``MountFormatter`` and nested ``ScopedFormatter`` wrappers.
    """
    scope: frozenset[int] | None = None
    current: object = formatter
    while True:
        if isinstance(current, (WireFormatter, CookieFormatter)):
            current = current.inner
        elif isinstance(current, ScopedFormatter):
            scope = current.statuses if scope is None else scope & current.statuses
            current = current.inner
        elif isinstance(current, MountFormatter):
            return _narrowed(scope, current.statuses())
        else:
            break
    if current is None:
        return frozenset()
    return scope


def checked_formatter(formatter: object) -> ErrorFormatter | None:
    """``formatter`` if it is ``None`` or a synchronous callable, else ``TypeError``."""
    if formatter is None:
        return None
    if (
        isinstance(formatter, type)
        or not callable(formatter)
        or inspect.iscoroutinefunction(formatter)
    ):
        raise TypeError("error_formatter must be a synchronous function of ErrorEvent")
    return cast(ErrorFormatter, formatter)


class UniqueConflict(Conflict):
    """A unique value is already in use: the answer to a ``UniqueViolation``."""

    code = "unique_conflict"
    message = "A unique value is already in use."


class ProtectedConflict(Conflict):
    """A row is still referenced: the answer to a ``ProtectedError``."""

    code = "protected"
    message = "This record is referenced by other records and cannot be deleted."


class CascadeTooLargeConflict(Conflict):
    """A python-enforced cascade exceeded its bound: the answer to
    ``CascadeTooLarge``."""

    code = "cascade_too_large"
    message = "Deleting this record would affect too many related records."


def not_found(_error: ObjectNotFound) -> APIError:
    return NotFound()


def unique_conflict(_error: UniqueViolation) -> APIError:
    return UniqueConflict()


def protected_conflict(_error: ProtectedError) -> APIError:
    return ProtectedConflict()


def cascade_too_large_conflict(_error: CascadeTooLarge) -> APIError:
    return CascadeTooLargeConflict()


def checked_handler(kind: object, handler: object) -> Handler:
    """``handler`` if a function can answer ``kind``, else ``TypeError``."""
    if not (isinstance(kind, type) and issubclass(kind, Exception)):
        raise TypeError(f"{kind!r} is not an exception class")
    if isinstance(handler, type) or not callable(handler):
        raise TypeError(f"{handler!r} must be a function of the exception")
    return cast(Handler, handler)


class ErrorRegistrar:
    """Decorator returned by ``app.errors.handle(SomeError)``."""

    def __init__(self, registry: ErrorRegistry, kind: type[Exception]) -> None:
        self.registry = registry
        self.kind = kind

    def __call__[T: Handler](self, handler: T) -> T:
        self.registry.add(self.kind, handler)
        return handler


class _DefinedErrorMeta(type):
    """Metaclass for ``define`` / ``define_many`` classes so they remain pickleable
    without binding each generated class at module top level."""


_DEFINED_BY_ID: WeakValueDictionary[tuple[str, str, str, int], type[APIError]] = (
    WeakValueDictionary()
)
_DEFINED_BY_CODE: WeakValueDictionary[tuple[str, str, str], type[APIError]] = (
    WeakValueDictionary()
)
_DEFINE_COUNTER = itertools.count(1)
ERROR_NAME_PART = re.compile(r"[^0-9A-Za-z]+")
ROW_PAIR_LENGTH = 2


def _reconstruct_defined_error(
    module: str, name: str, code: str, token: int
) -> _DefinedErrorMeta:
    found = _DEFINED_BY_ID.get((module, name, code, token))
    if found is not None:
        return cast(_DefinedErrorMeta, found)
    found = _DEFINED_BY_CODE.get((module, name, code))
    if found is None:
        importlib.import_module(module)
        found = _DEFINED_BY_CODE.get((module, name, code))
    if found is None:
        raise pickle.UnpicklingError(
            f"cannot resolve defined error {module}.{name} (code={code!r})"
        )
    return cast(_DefinedErrorMeta, found)


def _reduce_defined_error(
    cls: _DefinedErrorMeta,
) -> tuple[Callable[..., _DefinedErrorMeta], tuple[str, str, str, int]] | str:
    key = cls.__dict__.get("_defined_error_key")
    if isinstance(key, tuple):
        return (_reconstruct_defined_error, key)
    return cls.__qualname__


copyreg.pickle(_DefinedErrorMeta, _reduce_defined_error)


def _checked_status(status: int | None) -> int:
    if status is None or isinstance(status, bool):
        raise ValueError(
            f"status must be {MIN_ERROR_STATUS}-{MAX_ERROR_STATUS}, not {status}"
        )
    if not MIN_ERROR_STATUS <= int(status) <= MAX_ERROR_STATUS:
        raise ValueError(
            f"status must be {MIN_ERROR_STATUS}-{MAX_ERROR_STATUS}, not {status}"
        )
    return status


def _define(
    name: str,
    spec: ErrorSpec,
    *,
    base: type[APIError],
    commit: bool,
    module: str,
) -> type[APIError]:
    checked_details_schema(spec.details)
    if not (isinstance(base, type) and issubclass(base, APIError)):
        raise TypeError("base must be an APIError subclass")
    if not isinstance(commit, bool):
        raise TypeError("commit must be a bool")
    if not spec.code:
        raise ValueError("an error needs a non-empty code")
    status = _checked_status(spec.status)
    token = next(_DEFINE_COUNTER)
    key = (module, name, spec.code, token)
    attributes: dict[str, object] = {
        "status": status,
        "code": spec.code,
        "message": spec.message,
        "commit": commit,
        **({} if spec.details is None else {"details_schema": spec.details}),
        **({} if spec.datetime_utc is None else {"datetime_utc": spec.datetime_utc}),
        **(
            {}
            if spec.datetime_precision is None
            else {"datetime_precision": spec.datetime_precision}
        ),
        "__module__": module,
        "_defined_error_key": key,
    }
    meta: type = _DefinedErrorMeta if type(base) is type else type(base)
    created: type[APIError] = types.new_class(
        name,
        (base,),
        {"metaclass": meta},
        exec_body=lambda ns: ns.update(attributes),
    )
    _DEFINED_BY_ID[key] = created
    _DEFINED_BY_CODE[(module, name, spec.code)] = created
    return created


def define(  # noqa: PLR0913 - one keyword per documented option
    name: str,
    *,
    code: str,
    status: int,
    message: str,
    base: type[APIError] = APIError,
    commit: bool = False,
    details: type[Schema] | None = None,
    datetime_utc: Literal["+00:00", "Z"] | None = None,
    datetime_precision: Literal["us", "ms"] | None = None,
) -> type[APIError]:
    """A catalogue entry in one call: ``NotFound = errors.define("IdpNotFound",
    code="011_001", status=404, message="...")``. The result is an ordinary
    ``APIError`` subclass, so it works in ``raise``, in ``errors=(...)`` and in
    the OpenAPI document. The class form stays canonical; this is shorthand for
    it, and the class is attributed to the module that calls ``define``.
    ``details=`` is the ``Schema`` of one item of the error's ``details``."""
    module = sys._getframe(1).f_globals.get("__name__", __name__)
    spec = ErrorSpec(
        code=code,
        status=status,
        message=message,
        details=details,
        datetime_utc=datetime_utc,
        datetime_precision=datetime_precision,
    )
    return _define(name, spec, base=base, commit=commit, module=module)


@dataclass(frozen=True, slots=True)
class ErrorSpec:
    """One row of an ``errors.define_many(...)`` table.

    ``status`` defaults to the table's shared ``status=`` when omitted, and
    ``commit`` overrides the table's shared ``commit=`` when set. ``name`` sets
    the generated class name (and the table key when passed in a sequence);
    without it, a PascalCase class name is derived from the key or ``code``.
    """

    code: str
    status: int | None = None
    message: str = ""
    commit: bool | None = None
    details: type[Schema] | None = None
    base: type[APIError] | None = None
    name: str | None = None
    datetime_utc: Literal["+00:00", "Z"] | None = None
    datetime_precision: Literal["us", "ms"] | None = None


ErrorRow = ErrorSpec | tuple[int, str] | str


class ErrorTable(Mapping[str, type[APIError]]):
    """Read-only table of ``APIError`` subclasses built by ``errors.define_many``.

    Members are accessible both as mapping items (``Errors["not_found"]``) and as
    attributes (``Errors.not_found`` for valid Python identifiers that do not
    shadow ``Mapping`` methods). Because it implements
    ``Mapping[str, type[APIError]]`` and ``__getattr__ -> type[APIError]``, mypy
    types both lookup forms as ``type[APIError]``.
    """

    __slots__ = ("_entries",)

    def __init__(self, entries: Mapping[str, type[APIError]]) -> None:
        self._entries: dict[str, type[APIError]] = dict(entries)

    def __getitem__(self, key: str) -> type[APIError]:
        return self._entries[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def __getattr__(self, name: str) -> type[APIError]:
        try:
            return self._entries[name]
        except KeyError as exc:
            raise AttributeError(
                f"{type(self).__name__!r} has no error {name!r}"
            ) from exc

    def __dir__(self) -> list[str]:
        names = {k for k in self._entries if k.isidentifier()}
        return sorted({*super().__dir__(), *names})

    def __repr__(self) -> str:
        return f"ErrorTable({list(self._entries)!r})"

    def __reduce__(
        self,
    ) -> tuple[type[ErrorTable], tuple[dict[str, type[APIError]]]]:
        return (type(self), (dict(self._entries),))


def _error_class_name(raw: str) -> str:
    parts = [part for part in ERROR_NAME_PART.split(raw) if part]
    if not parts:
        return "DefinedError"
    joined = "".join(part[0].upper() + part[1:] for part in parts)
    if not joined.isidentifier():
        return f"Error{joined}"
    if keyword.iskeyword(joined):
        return f"{joined}Error"
    return joined


def _normalize_mapping_row(key: object, row: object) -> tuple[str, str, ErrorSpec]:
    if not isinstance(key, str):
        raise TypeError(f"error table keys must be str, not {type(key).__name__}")
    if not key:
        raise ValueError("an error needs a non-empty code")
    if isinstance(row, ErrorSpec):
        return key, row.name or _error_class_name(key), row
    if isinstance(row, str):
        return key, _error_class_name(key), ErrorSpec(code=key, message=row)
    if isinstance(row, tuple) and len(row) == ROW_PAIR_LENGTH:
        row_status, message = row
        if not isinstance(message, str):
            raise TypeError(f"error message for {key!r} must be str")
        return (
            key,
            _error_class_name(key),
            ErrorSpec(code=key, status=row_status, message=message),
        )
    raise TypeError(
        f"error row for {key!r} must be ErrorSpec, (status, message) or str"
    )


def _normalize_sequence_row(row: object) -> tuple[str, str, ErrorSpec]:
    if not isinstance(row, ErrorSpec):
        raise TypeError(
            f"sequence rows must be ErrorSpec instances, not {type(row).__name__}"
        )
    key = row.name or row.code
    if not key:
        raise ValueError("an error needs a non-empty code")
    return key, row.name or _error_class_name(row.code), row


def _iter_rows(
    table: Mapping[str, ErrorRow] | Sequence[ErrorSpec],
) -> list[tuple[str, str, ErrorSpec]]:
    if isinstance(table, Mapping):
        return [_normalize_mapping_row(k, v) for k, v in table.items()]
    if isinstance(table, Sequence) and not isinstance(table, str | bytes):
        return [_normalize_sequence_row(row) for row in table]
    raise TypeError("table must be a mapping or sequence of error rows")


def define_many(
    table: Mapping[str, ErrorRow] | Sequence[ErrorSpec],
    *,
    commit: bool = False,
    status: int | None = None,
    base: type[APIError] = APIError,
) -> ErrorTable:
    """Declare a catalogue of ``APIError`` subclasses with shared defaults.

    ``table`` is either a mapping (``code -> (status, message)``,
    ``code -> message`` when ``status=`` is set, or ``key -> ErrorSpec(...)``)
    or a sequence of ``ErrorSpec`` rows. ``commit=`` sets the default ``commit``
    flag for every row unless an ``ErrorSpec`` overrides it; ``status=`` sets a
    default HTTP status for rows that omit one; ``base=`` sets the default
    parent class.

    Returns an ``ErrorTable`` (a read-only ``Mapping[str, type[APIError]]`` that
    also exposes identifier keys as attributes). Each member is built through
    ``define`` and attributed to the calling module.
    """
    if not (isinstance(base, type) and issubclass(base, APIError)):
        raise TypeError("base must be an APIError subclass")
    if not isinstance(commit, bool):
        raise TypeError("commit must be a bool")
    if status is not None:
        _checked_status(status)
    rows = _iter_rows(table)
    module = sys._getframe(1).f_globals.get("__name__", __name__)
    entries: dict[str, type[APIError]] = {}
    seen_codes: set[str] = set()
    for key, class_name, spec in rows:
        if spec.code in seen_codes:
            raise ValueError(f"duplicate error code {spec.code!r}")
        if key in entries:
            raise ValueError(f"duplicate error key {key!r}")
        row_status = _checked_status(status if spec.status is None else spec.status)
        row_spec = replace(spec, status=row_status)
        entries[key] = _define(
            class_name,
            row_spec,
            base=base if spec.base is None else spec.base,
            commit=commit if spec.commit is None else spec.commit,
            module=module,
        )
        seen_codes.add(spec.code)
    return ErrorTable(entries)


INPUT_SOURCES = ("path", "query", "body")


class ValidationType(StrEnum):
    """The stable ``type`` of a request validation problem: Hinoki's own codes,
    the ones ``ErrorDetail.code`` carries. A code a custom validator raises
    itself is not a member and reaches an ``input_errors`` answer as plain text.
    """

    REQUIRED = "required"
    TYPE = "type"
    NULL = "null"
    NUL = "nul"
    FINITE = "finite"
    UUID = "uuid"
    DATETIME = "datetime"
    DATE = "date"
    TIME = "time"
    TIME_TZ = "time_tz"
    DURATION = "duration"
    DECIMAL = "decimal"
    BYTES = "bytes"
    PATH = "path"
    IPV4 = "ipv4"
    IPV6 = "ipv6"
    IPV4_NETWORK = "ipv4network"
    IPV6_NETWORK = "ipv6network"
    ONE_OF = "one_of"
    PATTERN = "pattern"
    MIN_LENGTH = "min_length"
    MAX_LENGTH = "max_length"
    GE = "ge"
    LE = "le"
    GT = "gt"
    LT = "lt"
    MULTIPLE_OF = "multiple_of"
    UNION = "union"
    DISCRIMINATOR_UNKNOWN = "discriminator_unknown"
    DISCRIMINATOR_REQUIRED = "discriminator_required"
    DISCRIMINATOR_TYPE = "discriminator_type"
    KEY_MIN_LENGTH = "key_min_length"
    KEY_MAX_LENGTH = "key_max_length"
    KEY_PATTERN = "key_pattern"
    DUPLICATE = "duplicate"
    DUPLICATE_FIELD = "duplicate_field"
    EXTRA_FORBIDDEN = "extra_forbidden"
    UNKNOWN = "unknown"
    DEPTH = "depth"
    TOO_DEEP = "too_deep"
    INVALID_INPUT = "invalid_input"


VALIDATION_TYPES = {member.value: member for member in ValidationType}

NON_DEFERABLE_VALIDATION_TYPES: frozenset[str] = frozenset(
    {
        ValidationType.REQUIRED,
        ValidationType.TYPE,
        ValidationType.NULL,
        ValidationType.NUL,
        "key_nul",
        "too_many_errors",
        ValidationType.EXTRA_FORBIDDEN,
        ValidationType.UNION,
        ValidationType.DISCRIMINATOR_REQUIRED,
        ValidationType.DISCRIMINATOR_TYPE,
        ValidationType.DISCRIMINATOR_UNKNOWN,
        ValidationType.DEPTH,
        ValidationType.TOO_DEEP,
        ValidationType.INVALID_INPUT,
        ValidationType.DUPLICATE_FIELD,
    }
)


@dataclass(frozen=True, slots=True)
class InputProblem:
    """One request validation problem, as an ``input_errors`` answer sees it.

    ``source`` is ``"path"``, ``"query"`` or ``"body"`` (``None`` when it
    cannot be told), ``loc`` the source, parameter and path
    (``("body", "payload", "name")``), ``field`` the last name in ``loc``,
    ``path`` the dotted path of the default ``details`` (``"payload.name"``),
    ``type`` a ``ValidationType`` (a custom validator's own code as text),
    ``msg`` Hinoki's message and ``ctx`` the bound broken (``{"max_length":
    5}``) or ``None``. ``detail`` is the ``ErrorDetail`` behind it. None of them
    holds the rejected input.
    """

    source: str | None
    loc: tuple[str | int, ...]
    field: str
    path: str
    type: ValidationType | str
    msg: str
    ctx: Mapping[str, object] | None
    detail: ErrorDetail


type InputAnswer = Callable[[tuple[InputProblem, ...]], APIError | None]


@dataclass(frozen=True, slots=True)
class InputErrors:
    """How an action answers request input that fails validation, per source.

    Each field takes an ``APIError`` subclass with a 4xx status and no
    ``details_schema``; the answer is that class built with the validation
    problems as its ``details``. ``body`` covers the body and uploaded files,
    ``query`` the query string (scalars, ``Query[Schema]``, filters and
    pagination), ``path`` the path parameters, and ``default`` any source left
    unset. A source without a class keeps the ``422 validation_error`` answer.
    When several sources fail, the first of path, query and body picks the
    class; the details list every problem.

        class BadPayload(errors.APIError):
            status, code, message = 400, "bad_payload", "Invalid payload."

        @http.post("/items", input_errors=errors.InputErrors(body=BadPayload))

    ``answer`` is a plain (not ``async``) function that receives every problem
    of the request at once as ``InputProblem`` objects and returns the
    ``APIError`` to answer with (4xx, not committing), or ``None`` to leave the
    failure to the classes above. ``declares`` lists the classes it may return,
    for the OpenAPI document and ``strict_errors``. ``input_errors=answer`` is
    short for ``InputErrors(answer=answer)``.
    """

    body: type[APIError] | None = None
    query: type[APIError] | None = None
    path: type[APIError] | None = None
    default: type[APIError] | None = None
    answer: InputAnswer | None = field(default=None, kw_only=True)
    declares: Sequence[type[APIError]] = field(default=(), kw_only=True)
    defer: Sequence[ValidationType | str] = field(default=(), kw_only=True)
    deferred: type[APIError] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        for name in (*INPUT_SOURCES, "default"):
            checked_input_error(name, getattr(self, name))
        checked_input_error("deferred", self.deferred)
        checked_answer_function(self.answer)
        if isinstance(self.declares, (str, bytes)) or not isinstance(
            self.declares, Iterable
        ):
            raise TypeError("InputErrors(declares=...) takes a list of classes")
        object.__setattr__(self, "declares", tuple(self.declares))
        for cls in self.declares:
            checked_input_error("declares", cls)
        object.__setattr__(self, "defer", checked_defer_types(self.defer))

    def answer_for(self, source: str | None) -> type[APIError] | None:
        """The class that answers a failure of ``source`` (``None``: unknown)."""
        own = getattr(self, source) if source in INPUT_SOURCES else None
        return own if own is not None else self.default

    @property
    def defer_codes(self) -> frozenset[str]:
        """The validation error codes deferred to ``Deferred.value()``."""
        return frozenset(str(item) for item in self.defer)

    @property
    def classes(self) -> tuple[type[APIError], ...]:
        """The distinct classes, declared ones first, then in field order."""
        found = (getattr(self, n) for n in (*INPUT_SOURCES, "default"))
        named = (*self.declares, *found, self.deferred)
        return tuple(dict.fromkeys(c for c in named if c is not None))


def checked_defer_types(defer: object) -> tuple[ValidationType | str, ...]:
    """Validate ``InputErrors(defer=...)``: semantic constraints only, never
    structural or type errors."""
    if isinstance(defer, (str, bytes)) or not isinstance(defer, Iterable):
        raise TypeError(
            "InputErrors(defer=...) takes a sequence of ValidationType or str"
        )
    items = tuple(defer)
    for item in items:
        if not isinstance(item, str) or not item:
            raise TypeError(
                "InputErrors(defer=...) items must be ValidationType or non-empty str"
            )
        code = str(item)
        if code in NON_DEFERABLE_VALIDATION_TYPES:
            raise ValueError(
                f"InputErrors(defer=...): {code!r} is structural and cannot be deferred"
            )
    return items


def checked_answer_function(answer: object) -> None:
    """``TypeError`` unless ``answer`` is ``None`` or a plain callable."""
    if answer is None:
        return
    if not callable(answer):
        raise TypeError(f"InputErrors(answer=...) takes a function, got {answer!r}")
    if inspect.iscoroutinefunction(answer):
        raise TypeError("InputErrors(answer=...) must be a plain function, not async")


def checked_input_answer(answer: object) -> APIError | None:
    """What an ``InputErrors.answer`` returned, if it can answer a request."""
    if answer is None:
        return None
    if inspect.isawaitable(answer):
        close = getattr(answer, "close", None)
        if callable(close):
            close()
        raise TypeError("InputErrors(answer=...) returned an awaitable")
    if not isinstance(answer, APIError):
        raise TypeError(
            f"InputErrors(answer=...) returned {type(answer).__name__}, "
            "not an APIError or None"
        )
    status = answer.status
    client_errors = range(HTTPStatus.BAD_REQUEST, HTTPStatus.INTERNAL_SERVER_ERROR)
    if isinstance(status, bool) or status not in client_errors or answer.commit:
        raise TypeError(
            "InputErrors(answer=...) must return a 4xx APIError that does not commit"
        )
    return answer


def checked_input_error(name: str, cls: object) -> None:
    """``TypeError`` unless ``cls`` is ``None`` or an ``APIError`` subclass that
    answers a 4xx status without committing and takes the problems as details."""
    if cls is None:
        return
    label = f"InputErrors({name}=...)"
    if not (isinstance(cls, type) and issubclass(cls, APIError)):
        raise TypeError(f"{label} takes an APIError subclass, got {cls!r}")
    if cls.details_schema is not None:
        raise TypeError(f"{label}: {cls.__name__} has a details_schema")
    try:
        sample = cls(details=[])
    except Exception as exc:
        raise TypeError(
            f"{label}: {cls.__name__}(details=[]) fails ({type(exc).__name__})"
        ) from None
    status = sample.status
    client_errors = range(HTTPStatus.BAD_REQUEST, HTTPStatus.INTERNAL_SERVER_ERROR)
    if isinstance(status, bool) or status not in client_errors:
        raise TypeError(f"{label}: {cls.__name__} must answer a 4xx status")
    if sample.commit:
        raise TypeError(f"{label}: {cls.__name__} commits (commit=True)")


@dataclass(frozen=True, slots=True)
class ErrorContract:
    """The wire shape of the app's errors, for the OpenAPI document.

    Declare it next to the ``error_formatter`` that produces that shape:
    ``body`` replaces the ``Error`` component, ``code_field`` names the field of
    ``body`` that holds the error code (the declared codes of an action are listed
    there as an ``enum``; ``None`` for a body that carries no code, which lists no
    ``enum``), and ``validation_body`` replaces the validation body, documented
    under ``validation_status`` (a formatter that answers invalid input with
    another status than ``422`` declares it here). ``details_field`` names the
    field of ``body`` (a list field, or an untyped one) that holds an error's
    ``details``: the typed details of an action's errors are documented there;
    without it they are not, because the formatter owns the shape.
    Without a contract the document describes Hinoki's default bodies.
    """

    body: type[Schema]
    code_field: str | None = "error"
    validation_body: type[Schema] | None = None
    validation_status: int = 422
    details_field: str | None = None

    def __post_init__(self) -> None:
        # Local import avoids a circular dependency: hinoki.schema imports this module.
        from hinoki.schema.base import Schema  # noqa: PLC0415

        status = self.validation_status
        client_errors = range(HTTPStatus.BAD_REQUEST, HTTPStatus.INTERNAL_SERVER_ERROR)
        if type(status) is not int or status not in client_errors:
            raise ValueError("ErrorContract.validation_status must be a 4xx status")
        declared = (("body", self.body), ("validation_body", self.validation_body))
        for name, kind in declared:
            if kind is None and name == "validation_body":
                continue
            if not (isinstance(kind, type) and issubclass(kind, Schema)):
                raise TypeError(f"ErrorContract.{name} must be a Schema subclass")
        self.check_fields()

    def check_fields(self) -> None:
        """``code_field`` and ``details_field`` name fields of ``body``, and the
        latter a list field (or an untyped one), which is how details are sent."""
        # Local import avoids a circular dependency: hinoki.schema imports this module.
        from hinoki.schema.base import schema_fields  # noqa: PLC0415

        fields = {s.wire_name: s for s in schema_fields(self.body).values()}
        for name in ("code_field", "details_field"):
            value = getattr(self, name)
            if value is not None and value not in fields:
                raise ValueError(
                    f"{name} {value!r} is not a field of {self.body.__name__}"
                )
        if self.details_field is not None:
            held = fields[self.details_field].ftype.kind
            if held not in {"list", "any"}:
                raise ValueError(
                    f"details_field {self.details_field!r} must be a list field "
                    f"(or untyped) of {self.body.__name__}, not {held}"
                )


def checked_contract(contract: object) -> ErrorContract | None:
    """``contract`` if it is ``None`` or an ``ErrorContract``, else ``TypeError``."""
    if contract is None or isinstance(contract, ErrorContract):
        return contract
    raise TypeError("error_contract must be an errors.ErrorContract")


NUMBER_WORDS = {
    "ge": ("greater_than_equal", "greater than or equal to"),
    "le": ("less_than_equal", "less than or equal to"),
    "gt": ("greater_than", "greater than"),
    "lt": ("less_than", "less than"),
}
# expected -> (received kind or None for any, pydantic type, message); first match wins.
TYPE_ENTRIES: dict[str, tuple[tuple[str | None, str, str], ...]] = {
    "int": (
        (
            "string",
            "int_parsing",
            "Input should be a valid integer, unable to parse string as an integer",
        ),
        (
            "number",
            "int_from_float",
            "Input should be a valid integer, got a number with a fractional part",
        ),
        (None, "int_type", "Input should be a valid integer"),
    ),
    "float": (
        (
            "string",
            "float_parsing",
            "Input should be a valid number, unable to parse string as a number",
        ),
        (None, "float_type", "Input should be a valid number"),
    ),
    "bool": (
        (
            "string",
            "bool_parsing",
            "Input should be a valid boolean, unable to interpret input",
        ),
        (None, "bool_type", "Input should be a valid boolean"),
    ),
    "str": ((None, "string_type", "Input should be a valid string"),),
    "array": ((None, "list_type", "Input should be a valid list"),),
    "object": (
        (
            None,
            "dict_type",
            "Input should be a valid dictionary or object to extract fields from",
        ),
    ),
    "uuid": ((None, "uuid_parsing", "Input should be a valid UUID"),),
    "datetime": ((None, "datetime_parsing", "Input should be a valid datetime"),),
    "date": ((None, "date_parsing", "Input should be a valid date"),),
}
FIXED_ENTRIES = {
    "required": ("missing", "Field required"),
    "uuid": ("uuid_parsing", "Input should be a valid UUID"),
    "datetime": ("datetime_parsing", "Input should be a valid datetime"),
    "date": ("date_parsing", "Input should be a valid date"),
    "one_of": ("literal_error", "Input should be one of the allowed values"),
    "pattern": ("string_pattern_mismatch", "String should match the required pattern"),
    "extra_forbidden": ("extra_forbidden", "Extra inputs are not permitted"),
}


def type_entry(problem: ErrorDetail) -> tuple[str, str] | None:
    for received, kind, message in TYPE_ENTRIES.get(problem.expected or "", ()):
        if received in {None, problem.got}:
            return kind, message
    return None


def length_entry(problem: ErrorDetail, limit: object) -> tuple[str, str]:
    least = problem.code == "min_length"
    suffix = "" if limit == 1 else "s"
    bound = "least" if least else "most"
    if problem.expected == "str":
        kind = "string_too_short" if least else "string_too_long"
        return kind, f"String should have at {bound} {limit} character{suffix}"
    if problem.expected == "bytes":
        kind = "bytes_too_short" if least else "bytes_too_long"
        return kind, f"Data should have at {bound} {limit} byte{suffix}"
    kind = "too_short" if least else "too_long"
    return kind, f"List should have at {bound} {limit} item{suffix}"


def bound_entry(problem: ErrorDetail) -> tuple[str, str] | None:
    limit = (problem.ctx or {}).get(problem.code)
    if limit is None:
        return None
    if problem.code in NUMBER_WORDS:
        kind, words = NUMBER_WORDS[problem.code]
        return kind, f"Input should be {words} {limit}"
    if problem.code in {"min_length", "max_length"}:
        return length_entry(problem, limit)
    return None


def entry_kind(problem: ErrorDetail) -> tuple[str, str]:
    """The pydantic ``type`` and English message for ``problem``."""
    found = (
        type_entry(problem)
        if problem.code == "type"
        else bound_entry(problem) or FIXED_ENTRIES.get(problem.code)
    )
    return found or ("value_error", problem.message)


def pydantic_entries(problems: Iterable[ErrorDetail]) -> list[dict[str, object]]:
    """``problems`` as pydantic's error entries ``{"type", "loc", "msg"[, "ctx"]}``,
    for an ``error_formatter`` that has to answer in that shape. A union failure
    and a code without a pydantic twin become a generic ``value_error`` carrying
    Hinoki's own message; the ``uuid`` crate's detailed text is not reproduced."""
    entries: list[dict[str, object]] = []
    for problem in problems:
        kind, message = entry_kind(problem)
        entry: dict[str, object] = {
            "type": kind,
            "loc": list(problem.loc or loc_of(problem.path)),
            "msg": message,
        }
        if problem.ctx and kind != "value_error":
            entry["ctx"] = dict(problem.ctx)
        entries.append(entry)
    return entries


class ErrorRegistry:
    """Maps exception classes to handlers; the most specific class wins."""

    def __init__(self) -> None:
        self.handlers: dict[type[Exception], Handler] = {}
        # Built-in translations, consulted after the application's handlers.
        self.defaults: dict[type[Exception], Handler] = {
            ObjectNotFound: not_found,
            UniqueViolation: unique_conflict,
            ProtectedError: protected_conflict,
            CascadeTooLarge: cascade_too_large_conflict,
        }
        self._formatter: ErrorFormatter | None = None
        self._mounts: list[tuple[str, ErrorFormatter]] = []
        self._wire: JSONRenderer | None = None
        self._cookie_format: CookieFormat | None = None
        self._bound: ErrorFormatter | None = None
        self.contract: ErrorContract | None = None

    @property
    def formatter(self) -> ErrorFormatter | None:
        """What the runtime calls for an error: the application's formatter,
        wrapped when JSON response settings change the default body."""
        return self._bound

    @formatter.setter
    def formatter(self, formatter: ErrorFormatter | None) -> None:
        self._formatter = formatter
        self._bind()

    def set_wire(self, renderer: JSONRenderer | None) -> None:
        """Write default error bodies with ``renderer`` (``None``: the stock form)."""
        self._wire = renderer
        self._bind()

    def set_cookie_format(self, cookie_format: CookieFormat) -> None:
        self._cookie_format = cookie_format
        self._bind()

    def _bind(self) -> None:
        formatter = self._formatter
        if self._mounts:
            formatter = MountFormatter(formatter, self._mounts)
        if formatter is not None and self._cookie_format is not None:
            formatter = CookieFormatter(formatter, self._cookie_format)
        wire = self._wire
        self._bound = formatter if wire is None else WireFormatter(formatter, wire)

    def set_contract(self, contract: ErrorContract | None) -> None:
        self.contract = checked_contract(contract)

    def set_formatter(self, formatter: ErrorFormatter | None) -> None:
        self.formatter = checked_formatter(formatter)

    def check_mounts(self, mounts: Sequence[tuple[str, ErrorFormatter]]) -> None:
        """Refuse a prefix that already has a mount formatter."""
        known = {prefix for prefix, _ in self._mounts}
        for prefix, _ in mounts:
            if prefix in known:
                raise ValueError(
                    f"a Mount at {prefix!r} already has an error_formatter"
                )
            known.add(prefix)

    def add_mounts(self, mounts: Sequence[tuple[str, ErrorFormatter]]) -> None:
        """Answer errors under each prefix with its formatter first."""
        self.check_mounts(mounts)
        if mounts:
            self._mounts.extend(mounts)
            self._bind()

    def handle(self, kind: type[Exception]) -> ErrorRegistrar:
        return ErrorRegistrar(self, kind)

    def add(self, kind: type[Exception], handler: Handler) -> None:
        checked = checked_handler(kind, handler)
        if kind in self.handlers:
            raise ValueError(f"a handler for {kind.__name__} is already registered")
        self.handlers[kind] = checked

    def find(self, exc: Exception) -> Handler | None:
        for table in (self.handlers, self.defaults):
            for klass in type(exc).__mro__:
                handler = table.get(klass)
                if handler is not None:
                    return handler
        return None

    def is_builtin(self, exc: Exception) -> bool:
        """Whether only synchronous built-in translations can answer ``exc``:
        no application handler matches it."""
        handler = self.find(exc)
        return handler is None or handler in self.defaults.values()

    def translate_builtin(self, exc: Exception) -> APIError | None:
        """``translate`` for an exception ``is_builtin`` accepted, without a
        coroutine."""
        handler = self.find(exc)
        if handler is None:
            return None
        try:
            result = handler(exc)
        except Exception:
            return None
        return result if isinstance(result, APIError) else None

    async def translate(self, exc: Exception) -> APIError | None:
        """The public error for ``exc``, or ``None`` if nothing handles it.

        A handler that fails or returns something else is treated as unhandled.
        """
        handler = self.find(exc)
        if handler is None:
            return None
        try:
            result = handler(exc)
            if inspect.isawaitable(result):
                result = await result
        except BaseException as failure:
            handler_error(failure)  # raises what is not the handler's own failure
            return None
        return result if isinstance(result, APIError) else None


# Re-exported at module end to avoid a circular import with hinoki.dberrors.
from hinoki.dberrors import CheckConflict as CheckConflict  # noqa: E402, PLC0414
from hinoki.dberrors import DbErrors as DbErrors  # noqa: E402, PLC0414
from hinoki.dberrors import ForeignKeyConflict as ForeignKeyConflict  # noqa: E402, PLC0414
from hinoki.dberrors import NotNullConflict as NotNullConflict  # noqa: E402, PLC0414
from hinoki.dberrors import on_duplicate as on_duplicate  # noqa: E402, PLC0414

__all__ = [
    "APIError",
    "BadRequest",
    "CascadeTooLarge",
    "CascadeTooLargeConflict",
    "Conflict",
    "DbErrors",
    "ErrorContract",
    "ErrorDetail",
    "ErrorEvent",
    "ErrorRegistry",
    "ErrorSpec",
    "ErrorTable",
    "EventError",
    "EventRegistrationError",
    "EventTimeout",
    "FieldError",
    "Forbidden",
    "InputErrors",
    "InputProblem",
    "InvalidBody",
    "LinkLimitExceeded",
    "ModelError",
    "ModelValidationError",
    "ModuleGraphError",
    "MultipleObjectsReturned",
    "NotFound",
    "ObjectNotFound",
    "ProtectedConflict",
    "ProtectedError",
    "RegistrationError",
    "RelationNotLoaded",
    "ShutdownError",
    "StartupError",
    "StoredLinksOverLimit",
    "TooManyRequests",
    "Unauthorized",
    "UniqueConflict",
    "UnknownLinkTarget",
    "UnknownUser",
    "ValidationError",
    "ValidationType",
    "define",
    "define_many",
    "scoped",
]
