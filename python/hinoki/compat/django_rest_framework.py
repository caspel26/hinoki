"""The ``django-rest-framework`` profile: Hinoki answering in the shapes Django
REST framework 3.18.3 on Django 6.1.4 (DEBUG off) was run to write, for an API
ported route by route.

``Hinoki(profile=PROFILE)`` changes:

* errors: ``{"detail": "..."}``; invalid input as **400** with messages grouped
  by field (``{"qty": ["A valid integer is required."]}``, nested objects and
  list positions as nested keys, ``non_field_errors`` for a whole object).
* the OpenAPI document, which describes those bodies under ``400``.
* a UTC datetime as ``Z``, and ``Set-Cookie`` written the way Django writes it.

``Schema`` and ``FilterSet`` are opt-in bases that read loose input and ignore
unknown keys.

An unmatched route, a 500 and a timeout keep Hinoki's body (Django answers HTML).
Not emulated: pagination (its ``next`` and ``previous`` links), messages for
rules not listed in ``bound_message`` and ``TYPE_MESSAGES`` (they keep Hinoki's
text) and the parser text of a JSON error. Not verified: other versions.
"""

from __future__ import annotations

from typing import cast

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
from hinoki.settings import CookieFormat, ResponseSettings

BAD_REQUEST = 400
UNAUTHORIZED = 401
NOT_FOUND = 404
NOT_ALLOWED = 405
UNPROCESSABLE = 422
NON_FIELD = "non_field_errors"
DATE_FORMAT = "Use one of these formats instead: "
TYPE_MESSAGES = {
    "int": "A valid integer is required.",
    "float": "A valid number is required.",
    "bool": "Must be a valid boolean.",
    "str": "Not a valid string.",
    "uuid": "Must be a valid UUID.",
    "date": f"Date has wrong format. {DATE_FORMAT}YYYY-MM-DD.",
    "datetime": (
        f"Datetime has wrong format. {DATE_FORMAT}"
        "YYYY-MM-DDThh:mm[:ss[.uuuuuu]][+HH:MM|-HH:MM|Z]."
    ),
}
RECEIVED = {"array": "list", "string": "str"}


class DRFError(Schema):
    """The body of an error: ``{"detail": "text"}``."""

    detail: str


class DRFValidationError(Schema):
    """The body of invalid input: messages keyed by field name, so only the
    key for a whole object is declared."""

    non_field_errors: list[str] | Unset = UNSET


def bound_message(problem: ErrorDetail) -> str | None:
    limit = bound_of(problem.code, problem.ctx)
    if limit is None:
        return None
    unit = "characters" if problem.expected == "str" else "elements"
    texts = {
        "ge": f"Ensure this value is greater than or equal to {limit}.",
        "le": f"Ensure this value is less than or equal to {limit}.",
        "max_length": f"Ensure this field has no more than {limit} {unit}.",
        "min_length": f"Ensure this field has at least {limit} {unit}.",
    }
    return texts.get(problem.code)


def type_message(problem: ErrorDetail) -> str | None:
    if problem.got == "null":
        return "This field may not be null."
    if problem.expected == "object" and problem.got in RECEIVED:
        received = RECEIVED[problem.got]
        return f"Invalid data. Expected a dictionary, but got {received}."
    return TYPE_MESSAGES.get(problem.expected or "")


def message_of(problem: ErrorDetail) -> str:
    if problem.code == "required":
        return "This field is required."
    if problem.code in {"uuid", "date", "datetime"}:
        return TYPE_MESSAGES[problem.code]
    found = type_message(problem) if problem.code == "type" else bound_message(problem)
    return found or problem.message


def keys_of(problem: ErrorDetail) -> list[str]:
    keys = [str(key) for key in field_keys(problem.loc)]
    whole = problem.expected == "object" and problem.got != "null"
    return [*keys, NON_FIELD] if whole or not keys else keys


def grouped(problems: tuple[ErrorDetail, ...]) -> dict[str, object]:
    """The messages as a tree keyed by field names and list positions."""
    tree: dict[str, object] = {}
    for problem in problems:
        *parents, last = keys_of(problem)
        node = tree
        for key in parents:
            child = node.setdefault(key, {})
            if not isinstance(child, dict):
                child = node[key] = {NON_FIELD: child}
            node = child
        found = node.setdefault(last, [])
        if isinstance(found, dict):
            found = found.setdefault(NON_FIELD, [])
        cast("list[str]", found).append(message_of(problem))
    return tree


def detail_text(event: ErrorEvent) -> str:
    text = event.message or event.code
    if event.status == NOT_ALLOWED:
        text = f'Method "{event.method}" not allowed.'
    elif event.status == UNAUTHORIZED and event.message in CREDENTIAL_TEXTS:
        text = "Authentication credentials were not provided."
    elif event.status == NOT_FOUND and event.message == NotFound.message:
        text = "Not found."
    elif event.code == "invalid_json":
        text = f"JSON parse error - {event.message}"
    return text


def error_formatter(event: ErrorEvent) -> Response | None:
    """DRF's error answers; ``None`` (Hinoki's body) where Django answers HTML
    and for a timeout."""
    unmatched = event.status == NOT_FOUND and event.route is None
    if unmatched or event.code in {"internal_error", "timeout"}:
        return None
    if event.status == UNPROCESSABLE and event.problems:
        return json_response(event, BAD_REQUEST, grouped(event.problems))
    return json_response(event, event.status, {"detail": detail_text(event)})


PROFILE = Profile(
    name="django-rest-framework",
    error_formatter=error_formatter,
    error_contract=ErrorContract(
        body=DRFError,
        code_field=None,
        validation_body=DRFValidationError,
        validation_status=BAD_REQUEST,
    ),
    response=ResponseSettings(datetime_utc="Z"),
    cookies=CookieFormat.DJANGO,
    schema_base=Schema,
    filterset_base=FilterSet,
)

__all__ = [
    "PROFILE",
    "DRFError",
    "DRFValidationError",
    "FilterSet",
    "Schema",
    "error_formatter",
]
