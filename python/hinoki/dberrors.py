"""Declarative database constraint error mappings for handwritten routes
(``db_errors=errors.DbErrors(...)``) and the ``errors.on_duplicate(...)``
duplicate-handling context manager."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from typing import Literal

from hinoki import core
from hinoki.errors import (
    APIError,
    Conflict,
    ProtectedError,
    UniqueConflict,
    define,
)

DbErrorKind = Literal["unique", "foreign_key", "check", "not_null", "protected"]
DbErrorChoice = type[APIError] | int

DB_ERROR_KINDS: tuple[DbErrorKind, ...] = (
    "unique",
    "foreign_key",
    "check",
    "not_null",
    "protected",
)

# Kept in sync with ``hinoki.runtime.responses.MAPPED_CAUSE`` to avoid a
# circular import between ``dberrors`` and ``runtime.responses``.
_MAPPED_CAUSE = "hinoki_mapped_cause"


class ForeignKeyConflict(Conflict):
    """A referenced record does not exist or is still referenced."""

    code = "foreign_key_conflict"
    message = "A referenced record does not exist or is still referenced."


class CheckConflict(Conflict):
    """A database check constraint failed."""

    code = "check_conflict"
    message = "The value violates a database constraint."


class NotNullConflict(Conflict):
    """A required column was null."""

    code = "not_null_conflict"
    message = "A required field is missing."


_STATUS_DEFAULTS: dict[str, tuple[str, str]] = {
    "unique": ("unique_conflict", "A unique value is already in use."),
    "foreign_key": (
        "foreign_key_conflict",
        "A referenced record does not exist or is still referenced.",
    ),
    "check": ("check_conflict", "The value violates a database constraint."),
    "not_null": ("not_null_conflict", "A required field is missing."),
    "protected": (
        "protected",
        "This record is referenced by other records and cannot be deleted.",
    ),
    "default": (
        "integrity_conflict",
        "The operation violates a database constraint.",
    ),
}

_STATUS_CACHE: dict[tuple[str, int], type[APIError]] = {}


def _is_client_status(status: object) -> bool:
    return (
        isinstance(status, int)
        and not isinstance(status, bool)
        and HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
    )


_CONFLICT_CLASSES: dict[str, type[APIError]] = {
    "unique": UniqueConflict,
    "foreign_key": ForeignKeyConflict,
    "check": CheckConflict,
    "not_null": NotNullConflict,
}


def _status_error_class(kind: str, status: int) -> type[APIError]:
    if status == HTTPStatus.CONFLICT and kind in _CONFLICT_CLASSES:
        return _CONFLICT_CLASSES[kind]
    key = (kind, status)
    cached = _STATUS_CACHE.get(key)
    if cached is not None:
        return cached
    code, message = _STATUS_DEFAULTS[kind]
    cls = define(
        f"Db{kind.title().replace('_', '')}{status}",
        code=code,
        status=status,
        message=message,
    )
    _STATUS_CACHE[key] = cls
    return cls


def _checked_error_class(label: str, cls: type[APIError]) -> type[APIError]:
    try:
        sample = cls()
    except Exception as exc:
        raise TypeError(
            f"{label}: {cls.__name__}() fails ({type(exc).__name__})"
        ) from None
    if not _is_client_status(sample.status):
        raise TypeError(f"{label}: {cls.__name__} must answer a 4xx status")
    if sample.commit:
        raise TypeError(f"{label}: {cls.__name__} commits (commit=True)")
    return cls


def _resolve_choice(name: str, choice: object) -> type[APIError] | None:
    if choice is None:
        return None
    label = f"DbErrors({name}=...)"
    if isinstance(choice, int) and not isinstance(choice, bool):
        if not _is_client_status(choice):
            raise ValueError(f"{label} status must be a 4xx HTTP status, got {choice}")
        return _status_error_class(name, choice)
    if isinstance(choice, type) and issubclass(choice, APIError):
        return _checked_error_class(label, choice)
    raise TypeError(
        f"{label} takes an APIError subclass or 4xx status int, got {choice!r}"
    )


def _error_kind(exc: Exception) -> DbErrorKind | None:
    kinds: tuple[tuple[type[Exception], DbErrorKind], ...] = (
        (core.UniqueViolation, "unique"),
        (core.ForeignKeyViolation, "foreign_key"),
        (core.CheckViolation, "check"),
        (core.NotNullViolation, "not_null"),
        (ProtectedError, "protected"),
    )
    return next((kind for err_type, kind in kinds if isinstance(exc, err_type)), None)


def _detached(answer: APIError) -> APIError:
    clone = type(answer).__new__(type(answer))
    clone.__dict__.update(answer.__dict__)
    clone.args = answer.args
    return clone


@dataclass(frozen=True, slots=True)
class DbErrors:
    """Declarative database constraint error mapping for routes, groups, APIs,
    mounts and applications.

    Each field accepts an ``APIError`` subclass (instantiated with no arguments,
    4xx status, ``commit=False``) or a 4xx HTTP status integer. Leaving
    ``unique`` unset when ``default`` is also unset answers ``UniqueViolation``
    with ``409 UniqueConflict``.

        @http.post("/orders", atomic=True, db_errors=errors.DbErrors(foreign_key=409))
    """

    unique: DbErrorChoice | None = None
    foreign_key: DbErrorChoice | None = None
    check: DbErrorChoice | None = None
    not_null: DbErrorChoice | None = None
    protected: DbErrorChoice | None = None
    default: DbErrorChoice | None = None

    def __post_init__(self) -> None:
        for name in (*DB_ERROR_KINDS, "default"):
            _resolve_choice(name, getattr(self, name))

    def answer_for(self, kind: DbErrorKind) -> type[APIError] | None:
        """The ``APIError`` class mapped to ``kind``, or ``None``."""
        own = _resolve_choice(kind, getattr(self, kind))
        if own is not None:
            return own
        fallback = _resolve_choice("default", self.default)
        if fallback is not None:
            return fallback
        if kind == "unique":
            return UniqueConflict
        return None

    def translate(self, exc: Exception) -> Exception:
        """Return the mapped ``APIError`` for ``exc``, or ``exc`` itself."""
        kind = _error_kind(exc)
        if kind is None:
            return exc
        cls = self.answer_for(kind)
        if cls is None:
            return exc
        answer = cls()
        setattr(answer, _MAPPED_CAUSE, exc)
        return answer

    @property
    def classes(self) -> tuple[type[APIError], ...]:
        """The distinct ``APIError`` classes this mapping can emit."""
        found = (self.answer_for(kind) for kind in DB_ERROR_KINDS)
        return tuple(dict.fromkeys(cls for cls in found if cls is not None))


def check_db_errors(value: object) -> DbErrors | None:
    if value is not None and not isinstance(value, DbErrors):
        raise ValueError(f"db_errors=... takes an errors.DbErrors, got {value!r}")
    return value


def _duplicate_from_error(error: type[APIError] | APIError) -> APIError:
    if isinstance(error, type) and issubclass(error, APIError):
        return _checked_error_class("on_duplicate(...)", error)()
    if isinstance(error, APIError):
        if not _is_client_status(error.status):
            raise TypeError("on_duplicate(...) error must have a 4xx status")
        if error.commit:
            raise TypeError("on_duplicate(...) error must not commit (commit=True)")
        return _detached(error)
    raise TypeError(
        f"on_duplicate(...) takes an APIError class or instance, got {error!r}"
    )


def _build_duplicate_answer(
    error: type[APIError] | APIError | None,
    status: int | None,
    code: str | None,
    message: str | None,
) -> APIError:
    if error is not None:
        if status is not None or code is not None or message is not None:
            raise TypeError(
                "on_duplicate() accepts either an APIError or status/code/message, "
                "not both"
            )
        return _duplicate_from_error(error)
    resolved_status = HTTPStatus.CONFLICT if status is None else status
    if not _is_client_status(resolved_status):
        raise ValueError(
            f"on_duplicate(status=...) must be a 4xx HTTP status, got {resolved_status}"
        )
    return APIError(
        "A unique value is already in use." if message is None else message,
        status=resolved_status,
        code="unique_conflict" if code is None else code,
    )


@contextmanager
def on_duplicate(
    error: type[APIError] | APIError | None = None,
    *,
    status: int | None = None,
    code: str | None = None,
    message: str | None = None,
    constraint: str | None = None,
) -> Iterator[None]:
    """Translate a ``UniqueViolation`` raised inside the block into a chosen
    4xx ``APIError`` (rolling back any enclosing transaction and leaking no
    key values or SQL).

        with errors.on_duplicate(DuplicateEmail):
            await User.acreate(email=payload.email)

        with errors.on_duplicate(status=400, code="duplicate_email", message="Taken."):
            await User.acreate(email=payload.email)
    """
    template = _build_duplicate_answer(error, status, code, message)
    try:
        yield
    except core.UniqueViolation as exc:
        if constraint is not None and getattr(exc, "constraint", None) != constraint:
            raise
        answer = _detached(template)
        setattr(answer, _MAPPED_CAUSE, exc)
        raise answer from exc
