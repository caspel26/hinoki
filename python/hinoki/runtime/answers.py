"""The checks of an ``http.Answer``: the action names it in its return annotation,
and a status other than the declared one is in ``responses=`` with the body the
answer carries."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hinoki.errors import RegistrationError
from hinoki.http.answer import Answer
from hinoki.runtime.responsecheck import ResponseContractError, union_arms

if TYPE_CHECKING:
    from hinoki.routing import Route
    from hinoki.schema.base import Schema


def returns_answer(annotation: object) -> bool:
    """Whether the return annotation names ``http.Answer``."""
    return any(
        isinstance(arm, type) and issubclass(arm, Answer)
        for arm in union_arms(annotation)
    )


def check_answers(route: Route, annotation: object) -> None:
    """``responses=`` needs an ``http.Answer`` arm to answer them with."""
    if route.responses and not returns_answer(annotation):
        raise RegistrationError(
            f"{route.name}: responses= are answered with an http.Answer; "
            "annotate the action -> T | http.Answer"
        )


def answer_status(route: Route, annotation: object, answer: Answer) -> int:
    """The status the answer sends; an answer the annotation does not name is a
    ``ResponseContractError``, as every lane refuses it alike."""
    if not returns_answer(annotation):
        raise ResponseContractError(
            f"{route.name} returned an http.Answer, but its return annotation "
            "does not name http.Answer"
        )
    return route.status if answer.chosen is None else answer.chosen


def other_body(route: Route, status: int, value: object) -> type[Schema] | None:
    """The body declared for ``status`` in ``responses=``, once ``value`` is
    checked against it (``None``: a status without a body, and no value)."""
    declared = dict(route.responses)
    if status not in declared:
        raise ResponseContractError(
            f"{route.name} returned an http.Answer with status {status}, which "
            "responses= does not declare"
        )
    body = declared[status].body
    if body is None and value is None:
        return None
    if body is None or not isinstance(value, body):
        expected = "no body" if body is None else body.__name__
        raise ResponseContractError(
            f"{route.name} returned a {type(value).__name__} with status "
            f"{status}, where responses= declares {expected}"
        )
    return body


def answer_headers(
    route: Route, headers: list[tuple[bytes, bytes]]
) -> list[tuple[bytes, bytes]]:
    """The headers of an answer, which leave ``Content-Type`` to the renderer
    (one added to the list after construction is refused here)."""
    if any(name.lower() == b"content-type" for name, _ in headers):
        raise ResponseContractError(
            f"{route.name} returned an http.Answer with a Content-Type header; "
            "the renderer sets it"
        )
    return headers
