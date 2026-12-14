"""What request validation failures answer: ``input_errors=errors.InputErrors(...)``
and the query keys refused by ``forbidden_query=``.

Only binding problems go through here; a ``ValidationError`` the action raises
itself keeps the default answer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from hinoki.errors import (
    INPUT_SOURCES,
    VALIDATION_TYPES,
    APIError,
    ErrorDetail,
    InputErrors,
    InputProblem,
    RegistrationError,
    ValidationError,
    checked_input_answer,
    loc_of,
)
from hinoki.runtime.responses import MAPPED_CAUSE

if TYPE_CHECKING:
    from hinoki.routing import Route
    from hinoki.runtime.binding import Binding, Param

# The ``InputErrors`` field that answers each binding source.
SOURCE_OF_PARAM = {
    "path": "path",
    "query": "query",
    "queryschema": "query",
    "filters": "query",
    "page": "query",
    "body": "body",
    "file": "body",
}
EXTRA_FORBIDDEN = "Extra inputs are not permitted"


def query_names(param: Param) -> set[str]:
    """The query keys one bound parameter reads, with the field names behind
    the aliases of a ``Query[Schema]``."""
    names: set[str] = set()
    if param.source == "query":
        names.add(param.name)
    elif param.source == "queryschema" and param.schema is not None:
        specs = param.schema.specs()
        names.update(specs, (spec.wire_name for spec in specs.values()))
    elif param.source == "page" and param.strategy is not None:
        names.update(param.strategy.names)
    elif param.source == "filters" and param.filters is not None:
        names.update(param.filters.produced_names())
    return names


def check_forbidden_reads(route: Route, params: Sequence[Param]) -> None:
    """A refused key cannot be one the action reads: the request carrying it
    could never bind."""
    read = set().union(*(query_names(param) for param in params))
    clash = [name for name in route.forbidden_query if name in read]
    if clash:
        raise RegistrationError(
            f"{route.name}: forbidden_query=... names query parameters the "
            f"action reads: {clash}"
        )


def forbidden_problems(
    route: Route, query: Mapping[str, Sequence[str]]
) -> list[ErrorDetail]:
    """An ``extra_forbidden`` problem for each refused key the query carries."""
    return [
        ErrorDetail(key, "extra_forbidden", EXTRA_FORBIDDEN, loc=("query", key))
        for key in route.forbidden_query
        if key in query
    ]


def detail_source(binding: Binding, detail: ErrorDetail) -> str | None:
    """The input source of one problem: its ``loc``, else the parameter its
    path starts with."""
    if detail.loc and detail.loc[0] in SOURCE_OF_PARAM:
        return SOURCE_OF_PARAM[str(detail.loc[0])]
    name = detail.path.split(".", 1)[0].split("[", 1)[0]
    for param in binding.params:
        if param.name == name and param.source in SOURCE_OF_PARAM:
            return SOURCE_OF_PARAM[param.source]
    return None


def failed_source(binding: Binding, error: ValidationError) -> str | None:
    """The first of path, query and body with a problem."""
    found = {detail_source(binding, d) for d in error.details}
    return next((source for source in INPUT_SOURCES if source in found), None)


def input_problem(binding: Binding, detail: ErrorDetail) -> InputProblem:
    """``detail`` as an ``InputErrors.answer`` receives it."""
    loc = detail.loc or loc_of(detail.path)
    names = [part for part in loc if isinstance(part, str)]
    return InputProblem(
        source=detail_source(binding, detail),
        loc=loc,
        field=names[-1] if names else "",
        path=detail.path,
        type=VALIDATION_TYPES.get(detail.code, detail.code),
        msg=detail.message,
        ctx=detail.ctx,
        detail=detail,
    )


def class_answer(
    choice: InputErrors, binding: Binding, error: ValidationError
) -> APIError | None:
    """The per-source class of ``choice`` built with the problems as details."""
    cls = choice.answer_for(failed_source(binding, error))
    if cls is None:
        return None
    return cls(
        details=[
            {"path": d.path, "code": d.code, "message": d.message}
            for d in error.details
        ]
    )


def input_answer(
    binding: Binding, error: ValidationError, *, deferred: bool = False
) -> Exception:
    """The ``InputErrors`` answer of a binding failure, else ``error`` itself:
    the ``answer`` function first, then ``deferred`` (if deferred), then the
    per-source classes."""
    choice = binding.route.input_errors
    if choice is None:
        return error
    answer: APIError | None = None
    if choice.answer is not None:
        problems = tuple(input_problem(binding, d) for d in error.details)
        answer = checked_input_answer(choice.answer(problems))
    if answer is None and deferred and choice.deferred is not None:
        answer = choice.deferred(
            details=[
                {"path": d.path, "code": d.code, "message": d.message}
                for d in error.details
            ]
        )
    if answer is None:
        answer = class_answer(choice, binding, error)
    if answer is None:
        return error
    setattr(answer, MAPPED_CAUSE, error)
    return answer


def input_sources(binding: Binding) -> set[str]:
    """The input sources whose problems the action can answer."""
    found = {
        SOURCE_OF_PARAM[p.source] for p in binding.params if p.source in SOURCE_OF_PARAM
    }
    if binding.route.forbidden_query:
        found.add("query")
    return found


def mapped_classes(binding: Binding) -> tuple[tuple[type[APIError], ...], bool]:
    """The ``InputErrors`` classes the action's inputs can answer, and whether
    one of its sources keeps the default validation answer."""
    choice = binding.route.input_errors
    sources = input_sources(binding)
    if choice is None:
        return (), bool(sources)
    has_deferred = any(p.deferred for p in binding.params)
    body_params = [p for p in binding.params if p.source == "body"]
    full_deferred_body = bool(body_params) and all(
        p.deferred and not p.defer_codes for p in body_params
    )
    answers = [
        (
            choice.deferred
            if source == "body" and full_deferred_body and choice.deferred is not None
            else choice.answer_for(source)
        )
        for source in sorted(sources)
    ]
    found = (*choice.declares, *answers)
    if has_deferred and choice.deferred is not None:
        found = (*found, choice.deferred)
    classes = tuple(dict.fromkeys(cls for cls in found if cls is not None))
    return classes, None in answers
