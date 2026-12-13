"""What request validation failures answer: ``input_errors=errors.InputErrors(...)``
and the query keys refused by ``forbidden_query=``.

Only binding problems go through here; a ``ValidationError`` the action raises
itself keeps the default answer.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from hinoki.errors import INPUT_SOURCES, APIError, ErrorDetail, ValidationError
from hinoki.runtime.responses import MAPPED_CAUSE

if TYPE_CHECKING:
    from hinoki.routing import Route
    from hinoki.runtime.binding import Binding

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


def input_answer(binding: Binding, error: ValidationError) -> Exception:
    """The ``InputErrors`` answer of a binding failure, else ``error`` itself."""
    choice = binding.route.input_errors
    if choice is None:
        return error
    cls = choice.answer_for(failed_source(binding, error))
    if cls is None:
        return error
    answer: APIError = cls(
        details=[
            {"path": d.path, "code": d.code, "message": d.message}
            for d in error.details
        ]
    )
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
    answers = [choice.answer_for(source) for source in sorted(sources)]
    classes = tuple(dict.fromkeys(cls for cls in answers if cls is not None))
    return classes, None in answers
