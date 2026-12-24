"""The answers a generated CRUD resource gives to constraint failures:
``crud(errors=CrudErrors(...))``.

The plan runs outside the action's transaction, so the writes are already rolled
back, and it only changes how an error is rendered: access, scope and owner checks
run before it and never go through it.
"""

from __future__ import annotations

import logging
from typing import Any, cast

from hinoki import core
from hinoki.errors import APIError, ProtectedError, ValidationError
from hinoki.resources import (
    ACTIONS,
    ERROR_KIND_ACTIONS,
    GENERATED,
    CrudBase,
    CrudErrorKind,
    CrudErrors,
    CrudFailure,
    _CrudConfig,
    answer_problem,
)
from hinoki.routing import Route
from hinoki.runtime.endings import handler_error
from hinoki.runtime.responses import MAPPED_CAUSE

log = logging.getLogger("hinoki.runtime")


def failure_kind(error: Exception, resource: _CrudConfig) -> CrudErrorKind | None:
    """The kind of failure ``error`` is for ``resource``, or ``None``."""
    kinds: tuple[
        tuple[type[Exception] | tuple[type[Exception], ...], CrudErrorKind], ...
    ] = (
        (core.UniqueViolation, "duplicate"),
        (ValidationError, "validation"),
        (resource.model.NotFound, "not_found"),
        ((core.ForeignKeyViolation, ProtectedError), "reference"),
    )
    return next((kind for types, kind in kinds if isinstance(error, types)), None)


def problem_details(error: ValidationError) -> list[dict[str, Any]]:
    """The same entries the default validation answer carries."""
    return [
        {"path": d.path, "code": d.code, "message": d.message} for d in error.details
    ]


def detached(answer: APIError) -> APIError:
    """A copy of ``answer`` that the marker can be set on: a function may hand
    back one shared instance. Built without calling ``__init__``, which a subclass
    may give arguments that ``copy.copy`` would not pass back."""
    clone = type(answer).__new__(type(answer))
    clone.__dict__.update(answer.__dict__)
    clone.args = answer.args
    return clone


class CrudErrorPlan:
    """The error mapping of one generated action."""

    __slots__ = ("action", "errors", "resource")

    def __init__(self, action: str, resource: _CrudConfig, errors: CrudErrors) -> None:
        self.action = action
        self.resource = resource
        self.errors = errors

    def translate(self, error: Exception) -> Exception:
        """The mapped ``APIError`` for ``error``, or ``error`` itself when this
        resource does not map its kind, the action does not apply, or the mapping
        cannot answer."""
        kind = failure_kind(error, self.resource)
        if kind is None or self.action not in ERROR_KIND_ACTIONS[kind]:
            return error
        choice = getattr(self.errors, kind)
        if choice is None:
            return error
        answer = self._answer(kind, choice, error)
        if answer is None:
            return error
        setattr(answer, MAPPED_CAUSE, error)
        return answer

    def _answer(
        self, kind: CrudErrorKind, choice: Any, error: Exception
    ) -> APIError | None:
        try:
            if isinstance(choice, type):
                answer = (
                    choice(details=problem_details(error))
                    if isinstance(error, ValidationError)
                    else choice()
                )
            else:
                answer = choice(
                    CrudFailure(
                        kind=kind,
                        action=cast(Any, self.action),
                        model=self.resource.model,
                        constraint=getattr(error, "constraint", None),
                        error=error,
                    )
                )
        except BaseException as exc:
            # Raises what is not the function's own failure. A plain function is
            # never cancelled, so a ``CancelledError`` is its own.
            handler_error(exc, cancelled=False)
            self._refused(kind, f"raised {type(exc).__name__}")
            return None
        if answer is None:
            return None
        if (problem := answer_problem(answer)) is not None:
            self._refused(kind, f"answer {problem}")
            return None
        return detached(answer)

    def _refused(self, kind: str, reason: str) -> None:
        log.warning(
            "crud errors of %s %s: the %s mapping %s; using the default answer",
            self.resource.model.__name__,
            self.action,
            kind,
            reason,
        )


def crud_error_plan(route: Route) -> CrudErrorPlan | None:
    """The plan of a generated CRUD action whose resource maps errors, else ``None``.
    A handwritten action of a ``@crud`` class declares its own errors."""
    action = getattr(route.handler, "__name__", "")
    owner = route.owner
    if (
        action not in ACTIONS
        or not getattr(route.handler, GENERATED, False)
        or not (isinstance(owner, type) and issubclass(owner, CrudBase))
    ):
        return None
    resource = vars(owner).get("resource")
    if not isinstance(resource, _CrudConfig) or resource.errors is None:
        return None
    return CrudErrorPlan(action, resource, resource.errors)
