"""Every public error type: HTTP-facing ``APIError`` subclasses, the registry that
translates other exceptions, and the framework's own failures.

Use it as a namespace: ``from hinoki import errors`` then ``errors.NotFound``.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, cast

from hinoki.core import UniqueViolation

if TYPE_CHECKING:
    from hinoki.http.response import Response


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


@dataclass(frozen=True, slots=True)
class ErrorDetail:
    """One validation problem: where, a stable code, and a readable message."""

    path: str
    code: str
    message: str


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
    """A row still references the one being deleted through a ``RESTRICT`` or
    ``NO_ACTION`` python-enforced foreign key. Nothing was deleted."""


class CascadeTooLarge(ModelError):
    """A python-enforced delete would touch more than ``MAX_CASCADE_ROWS`` rows or
    follow more than ``MAX_CASCADE_DEPTH`` levels. Nothing was deleted."""


class MigrationError(Exception):
    """A migration cannot be planned, verified or applied."""


class DestructiveMigration(MigrationError):
    """The plan loses data or may fail on existing rows and was not allowed."""


class APIError(Exception):
    """An error with a public HTTP representation.

    Subclasses set ``status``, ``code`` and ``message``; an instance may
    override them, which is how a handler answers with a status of its own:
    ``APIError("Card declined", status=402, code="card_declined")``.
    ``details`` is public data, never internal state.

    ``commit=True`` (or a ``commit = True`` class attribute) makes the
    outermost ``atomic`` scope the error leaves commit its writes instead of
    rolling them back, then the error is answered as usual: "delete the expired
    session, then answer 401".
    """

    status: int = HTTPStatus.INTERNAL_SERVER_ERROR
    code: str = "internal_error"
    message: str = "Internal server error."
    commit: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status: int | None = None,
        details: list[dict[str, Any]] | None = None,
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
        self.details = details
        self.headers = headers or {}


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


class NotFound(APIError):
    status = HTTPStatus.NOT_FOUND
    code = "not_found"
    message = "Not found."


class Conflict(APIError):
    status = HTTPStatus.CONFLICT
    code = "conflict"
    message = "The request conflicts with the current state."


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
    - ``route``: registered route template (e.g. ``"/items/{item_id}"``), or ``None``
      before routing or when no route matched (unmatched 404, 405).
    - ``query``: raw query string without a leading ``?``. May contain user-supplied
      values and is never emitted automatically in default error responses or logs.
    - ``allowed_methods``: allowed HTTP methods on ``405`` responses (from the
      router's ``Allow`` header), or ``()`` otherwise.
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


ErrorFormatter = Callable[[ErrorEvent], "Response | None"]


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
        self.formatter: ErrorFormatter | None = None

    def set_formatter(self, formatter: ErrorFormatter | None) -> None:
        self.formatter = checked_formatter(formatter)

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
        except Exception:
            return None
        return result if isinstance(result, APIError) else None
