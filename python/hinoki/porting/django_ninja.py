"""The ``django-ninja`` profile: Hinoki answering in the shapes django-ninja
1.5.1 on Django 6.0.1 (DEBUG off) was run to write, for an API ported route by
route.

Application-level effects apply through ``Hinoki(profile=PROFILE)``:

* ``error_formatter``: an error as ``{"detail": ...}`` (any status an
  application error raises, as ``HttpError`` writes it); a 422 as pydantic's
  entries; an unmatched route, a 405, an unhandled exception (500) and a timeout
  (504) keep Hinoki's body.
* ``error_contract``: the OpenAPI document describes those bodies.
* ``response``: JSON with ``", "`` and ``": "`` separators, ASCII escapes,
  ``application/json; charset=utf-8``, a UTC datetime as ``Z`` and fractions cut
  to milliseconds.
* ``cookies``: ``Set-Cookie`` written the way Django writes it.

Declaration-level effects are opt-in helpers, never applied globally: ``Schema``
(reads ``"5"`` as ``5``, ignores unknown keys), ``FilterSet`` (ignores unknown
query keys), ``LimitOffset`` (``{"items": [...], "count": n}``, bounded) and
``crud`` (``crud`` with that pagination and an unordered list).

Run against django-ninja and pinned as literal bytes in ``tests/profiletest.py``:
the 422 entries (``type``, ``loc``, ``msg``, ``ctx`` for a broken bound, never
``input``), ``{"detail": "Unauthorized"}`` for a 401, ``{"detail": "Cannot parse
request body"}`` for a body that is not JSON, the JSON bytes of datetimes,
``Decimal``, ``UUID`` and non-ASCII text, and the pagination shape.

Not emulated, because django-ninja leaves them to Django: the HTML pages of an
unmatched URL, a 405, a 500 and a ``PermissionDenied``. The message text of
every other error is Hinoki's own. Not verified: other django-ninja or Django
versions.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, ClassVar, cast

from hinoki.errors import ErrorContract, ErrorEvent, Unauthorized, pydantic_entries
from hinoki.filters import FilterSet as HinokiFilterSet
from hinoki.http import Response
from hinoki.pagination import LimitOffsetPagination, OffsetPage, Page
from hinoki.profiles import Profile
from hinoki.resources import crud as hinoki_crud
from hinoki.schema import UNSET, Coerce, SchemaConfig, SchemaExtra, Unset
from hinoki.schema import Schema as HinokiSchema
from hinoki.settings import CookieFormat, ResponseSettings

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
UNAUTHORIZED = 401
NOT_FOUND = 404
NOT_ALLOWED = 405
UNPROCESSABLE = 422
# What Hinoki answers for itself, and never as an application error: an unhandled
# exception and a request that ran out of time.
DEFAULT_BODY_CODES = frozenset({"internal_error", "timeout"})
# The two texts Hinoki gives a request without a usable credential; django-ninja
# writes ``Unauthorized`` for those, and the text an application chose otherwise.
CREDENTIAL_TEXTS = frozenset({Unauthorized.message, "Invalid credentials."})


class Schema(
    HinokiSchema, config=SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)
):
    """A ``Schema`` that reads loose input (``"5"`` as ``5``, ``"yes"`` as
    ``True``) and ignores unknown keys, as a django-ninja ``Schema`` does."""


class FilterSet(HinokiFilterSet):
    """A ``FilterSet`` that ignores unknown query keys (``?zz=1``)."""

    extra: ClassVar[str] = "ignore"  # type: ignore[assignment]
    # The empty base needs one filter-like member to exist; a subclass that sets
    # no ordering of its own gets none (see ``__init_subclass__``).
    ordering: ClassVar[tuple[str, ...]] = ("id",)

    def __init_subclass__(cls, **kwargs: object) -> None:
        if "ordering" not in cls.__dict__ and cls.__mro__[1] is FilterSet:
            cls.ordering = ()
        super().__init_subclass__(**kwargs)


class NinjaError(Schema):
    """The body of an error: ``{"detail": "text"}``."""

    detail: str


class NinjaValidationEntry(Schema):
    """One 422 entry: pydantic's ``type``, ``loc`` and ``msg`` (``ctx`` when a
    bound was broken)."""

    type: str
    loc: list[str | int]
    msg: str
    ctx: dict[str, object] | Unset = UNSET


class NinjaValidationError(Schema):
    """The body of a 422: ``{"detail": [entry, ...]}``."""

    detail: list[NinjaValidationEntry]


def items_and_count(page: OffsetPage[Any] | Page[Any]) -> dict[str, object]:
    """The envelope ``{"items": [...], "count": n}`` of a django-ninja page."""
    return {"items": page.items, "count": page.total}


LimitOffset = LimitOffsetPagination(
    limit=100, max_limit=1000, cap_limit=True, envelope=items_and_count
)


def detail_text(event: ErrorEvent) -> str:
    if event.status == UNAUTHORIZED and event.message in CREDENTIAL_TEXTS:
        return "Unauthorized"
    if event.code == "invalid_json":
        return "Cannot parse request body"
    return event.message or event.code


def error_formatter(event: ErrorEvent) -> Response | None:
    """``{"detail": ...}`` for an application error and a framework 4xx;
    pydantic's entries for a 422; ``None`` (Hinoki's body) for an unmatched
    route, a 405 and the codes in ``DEFAULT_BODY_CODES``."""
    status = event.status
    if (
        event.code in DEFAULT_BODY_CODES
        or status == NOT_ALLOWED
        or (status == NOT_FOUND and event.route is None)
    ):
        return None
    detail: object = (
        pydantic_entries(event.problems)
        if status == UNPROCESSABLE and event.problems
        else detail_text(event)
    )
    return Response(
        status,
        json.dumps({"detail": detail}),
        headers=event.headers,
        content_type=JSON_CONTENT_TYPE,
    )


PROFILE = Profile(
    name="django-ninja",
    error_formatter=error_formatter,
    error_contract=ErrorContract(
        body=NinjaError, code_field=None, validation_body=NinjaValidationError
    ),
    response=ResponseSettings(
        json_separators="spaced",
        ensure_ascii=True,
        json_charset=True,
        datetime_utc="Z",
        datetime_precision="ms",
    ),
    cookies=CookieFormat.DJANGO,
    schema_base=Schema,
    filterset_base=FilterSet,
    pagination=LimitOffset,
    crud_defaults={"pagination": LimitOffset, "stable_order": False},
)


def defaulted[**P, R](
    function: Callable[P, R], defaults: Mapping[str, object]
) -> Callable[P, R]:
    """``function`` with keyword defaults that an explicit argument overrides;
    the signature (and so the checking) of ``function`` is kept."""
    untyped: Callable[..., R] = function
    return cast("Callable[P, R]", partial(untyped, **defaults))


crud = defaulted(hinoki_crud, PROFILE.crud_defaults or {})

__all__ = [
    "PROFILE",
    "FilterSet",
    "LimitOffset",
    "NinjaError",
    "NinjaValidationError",
    "Schema",
    "crud",
    "error_formatter",
    "items_and_count",
]
