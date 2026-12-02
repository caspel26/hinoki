"""The ``litestar`` profile: Hinoki answering in the shapes Litestar 2.25.0 (with
msgspec 0.23.0, debug off) was run to write, for an API ported route by route.

``Hinoki(profile=PROFILE)`` changes:

* errors: ``{"status_code": n, "detail": "..."}``, including an unmatched route,
  a 405 and a 500.
* invalid input as **400** with ``extra``, holding the first problem only, in
  msgspec's words.
* the OpenAPI document, which describes those bodies under ``400``.
* a UTC datetime as ``Z``.

``Schema`` and ``FilterSet`` are opt-in bases that read loose input and ignore
unknown keys.

A timeout keeps Hinoki's body. Not emulated: a path parameter of the wrong type
(Litestar answers 404), messages for rules not listed in ``message_of`` (they
keep Hinoki's text), the position in a JSON error and the answer to a request
without a body. Not verified: other versions.
"""

from __future__ import annotations

from hinoki.compat.django_ninja import FilterSet
from hinoki.compat.porting import (
    CREDENTIAL_TEXTS,
    Schema,
    bound_of,
    field_keys,
    json_response,
)
from hinoki.errors import ErrorContract, ErrorDetail, ErrorEvent, NotFound
from hinoki.http import Response
from hinoki.profiles import Profile
from hinoki.schema import UNSET, Unset
from hinoki.settings import ResponseSettings

BAD_REQUEST = 400
UNAUTHORIZED = 401
NOT_FOUND = 404
NOT_ALLOWED = 405
UNPROCESSABLE = 422
SERVER_ERROR = 500
# The names msgspec uses for the kinds of JSON values and declared types.
NAMES = {"string": "str", "int": "int", "float": "float", "bool": "bool"}
NAMES |= {"str": "str", "array": "array", "object": "object", "null": "null"}
FIXED_DETAILS = {
    NOT_ALLOWED: "Method Not Allowed",
    SERVER_ERROR: "Internal Server Error",
}


class LitestarError(Schema):
    """The body of an error."""

    status_code: int
    detail: str


class LitestarProblem(Schema):
    message: str
    key: str
    source: str


class LitestarValidationError(Schema):
    """The body of invalid input."""

    status_code: int
    detail: str
    extra: list[LitestarProblem] | Unset = UNSET


def bound_message(problem: ErrorDetail) -> str | None:
    limit = bound_of(problem.code, problem.ctx)
    sign = {"ge": ">=", "le": "<=", "min_length": ">=", "max_length": "<="}.get(
        problem.code
    )
    if limit is None or sign is None:
        return None
    if problem.code.endswith("_length"):
        kind = "str" if problem.expected == "str" else "array"
        return f"Expected `{kind}` of length {sign} {limit}"
    return f"Expected `{type(limit).__name__}` {sign} {limit}"


def message_of(problem: ErrorDetail) -> str:
    if problem.code == "required":
        return f"Object missing required field `{problem.loc[-1]}`"
    if problem.code == "type":
        expected = NAMES.get(problem.expected or "")
        received = NAMES.get(problem.got or "")
        if expected and received:
            return f"Expected `{expected}`, got `{received}`"
    return bound_message(problem) or problem.message


def key_of(problem: ErrorDetail) -> str:
    """``items[0].qty``; the parameter name for a missing field or a whole body."""
    keys = field_keys(problem.loc)
    if not keys or problem.code == "required":
        return str(problem.loc[1]) if len(problem.loc) > 1 else problem.path
    text = ""
    for key in keys:
        text += f"[{key}]" if isinstance(key, int) else f".{key}"
    return text.removeprefix(".")


def invalid(event: ErrorEvent) -> Response:
    problem = event.problems[0]
    query = f"?{event.query}" if event.query else ""
    body = {
        "status_code": BAD_REQUEST,
        "detail": f"Validation failed for {event.method} {event.path}{query}",
        "extra": [
            {
                "message": message_of(problem),
                "key": key_of(problem),
                "source": str(problem.loc[0]) if problem.loc else "body",
            }
        ],
    }
    return json_response(event, BAD_REQUEST, body)


def detail_text(event: ErrorEvent) -> str:
    text = event.message or event.code
    unmatched = event.status == NOT_FOUND and event.route is None
    if event.status in FIXED_DETAILS:
        text = FIXED_DETAILS[event.status]
    elif unmatched or (event.status == NOT_FOUND and text == NotFound.message):
        text = "Not Found"
    elif event.status == UNAUTHORIZED and text in CREDENTIAL_TEXTS:
        text = "Unauthorized"
    elif event.code == "invalid_json":
        text = "JSON is malformed"
    return text


def error_formatter(event: ErrorEvent) -> Response | None:
    """Litestar's error answers; ``None`` (Hinoki's body) for a timeout."""
    if event.code == "timeout":
        return None
    if event.status == UNPROCESSABLE and event.problems:
        return invalid(event)
    body = {"status_code": event.status, "detail": detail_text(event)}
    return json_response(event, event.status, body)


PROFILE = Profile(
    name="litestar",
    error_formatter=error_formatter,
    error_contract=ErrorContract(
        body=LitestarError,
        code_field=None,
        validation_body=LitestarValidationError,
        validation_status=BAD_REQUEST,
    ),
    response=ResponseSettings(datetime_utc="Z"),
    schema_base=Schema,
    filterset_base=FilterSet,
)

__all__ = [
    "PROFILE",
    "FilterSet",
    "LitestarError",
    "LitestarValidationError",
    "Schema",
    "error_formatter",
]
