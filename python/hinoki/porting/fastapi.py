"""The ``fastapi`` profile: Hinoki answering in the shapes FastAPI 0.165.0 (with
pydantic 2.14.4 and Starlette 1.10.0) was run to write, for an API ported route
by route.

``Hinoki(profile=PROFILE)`` changes the error bodies and their OpenAPI
description: ``{"detail": ...}`` for errors, an unmatched route, a 405 and a 401;
a 422 as pydantic's entries; a body that is not JSON as a 422; a 500 as plain
text. FastAPI's default JSON and datetime form are already Hinoki's.

``Schema`` and ``FilterSet`` are opt-in bases that read loose input and ignore
unknown keys.

Not emulated: the ``input`` key of a 422 entry (Hinoki never echoes rejected
input), the position and parser text of a JSON error, and the answer to a
request without a body. Not verified: other FastAPI or pydantic versions.
"""

from __future__ import annotations

from hinoki.errors import ErrorContract, ErrorDetail, ErrorEvent, pydantic_entries
from hinoki.http import Response
from hinoki.porting import NO_CREDENTIAL, Schema, json_response
from hinoki.porting.django_ninja import FilterSet
from hinoki.profiles import Profile
from hinoki.schema import UNSET, Unset

UNAUTHORIZED = 401
NOT_ALLOWED = 405
UNPROCESSABLE = 422
SERVER_ERROR = 500
BROKEN_JSON = {"type": "json_invalid", "loc": ["body"], "msg": "JSON decode error"}


class FastAPIError(Schema):
    """The body of an error: ``{"detail": "text"}``."""

    detail: str


class FastAPIValidationEntry(Schema):
    """One 422 entry: ``type``, ``loc``, ``msg`` and ``ctx`` for a broken bound."""

    type: str
    loc: list[str | int]
    msg: str
    ctx: dict[str, object] | Unset = UNSET


class FastAPIValidationError(Schema):
    """The body of a 422: ``{"detail": [entry, ...]}``."""

    detail: list[FastAPIValidationEntry]


def validation_entries(problems: tuple[ErrorDetail, ...]) -> list[dict[str, object]]:
    """Pydantic's entries, with a body ``loc`` that skips the parameter name."""
    entries = pydantic_entries(problems)
    for entry, problem in zip(entries, problems, strict=True):
        if problem.loc[:1] == ("body",):
            entry["loc"] = ["body", *problem.loc[2:]]
    return entries


def detail_of(event: ErrorEvent) -> object:
    if event.status == NOT_ALLOWED:
        return "Method Not Allowed"
    if event.code == "not_found" and event.route is None:
        return "Not Found"
    if event.status == UNAUTHORIZED and event.message == NO_CREDENTIAL:
        return "Not authenticated"
    return event.message or event.code


def error_formatter(event: ErrorEvent) -> Response | None:
    """FastAPI's error answers; ``None`` (Hinoki's body) for a timeout."""
    if event.code == "timeout":
        return None
    if event.code == "internal_error":
        return Response(
            SERVER_ERROR,
            "Internal Server Error",
            headers=event.headers,
            content_type="text/plain; charset=utf-8",
        )
    if event.code in ("invalid_json", "missing_body"):
        entry = (
            BROKEN_JSON
            if event.code == "invalid_json"
            else {"type": "missing", "loc": ["body"], "msg": "Field required"}
        )
        return json_response(event, UNPROCESSABLE, {"detail": [entry]})
    detail = (
        validation_entries(event.problems)
        if event.status == UNPROCESSABLE and event.problems
        else detail_of(event)
    )
    return json_response(event, event.status, {"detail": detail})


PROFILE = Profile(
    name="fastapi",
    error_formatter=error_formatter,
    error_contract=ErrorContract(
        body=FastAPIError, code_field=None, validation_body=FastAPIValidationError
    ),
    schema_base=Schema,
    filterset_base=FilterSet,
)

__all__ = [
    "PROFILE",
    "FastAPIError",
    "FastAPIValidationError",
    "FilterSet",
    "Schema",
    "error_formatter",
]
