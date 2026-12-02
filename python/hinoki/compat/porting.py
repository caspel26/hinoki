"""What the porting profiles of other frameworks share."""

from __future__ import annotations

import json
from collections.abc import Mapping

from hinoki.errors import ErrorEvent, Unauthorized
from hinoki.http import Response
from hinoki.schema import Coerce, SchemaConfig, SchemaExtra
from hinoki.schema import Schema as HinokiSchema

# The two texts Hinoki gives a request without a usable credential; each
# framework writes its own for those, and the text an application chose otherwise.
CREDENTIAL_TEXTS = frozenset({Unauthorized.message, "Invalid credentials."})


class Schema(
    HinokiSchema, config=SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)
):
    """A ``Schema`` that reads loose input (``"5"`` as ``5``) and ignores
    unknown keys, as the ported frameworks do by default."""


def json_response(event: ErrorEvent, status: int, body: object) -> Response:
    """``body`` as compact UTF-8 JSON, keeping the headers of the error."""
    return Response(
        status,
        json.dumps(body, separators=(",", ":"), ensure_ascii=False),
        headers=event.headers,
        content_type="application/json",
    )


def field_keys(loc: tuple[str | int, ...]) -> tuple[str | int, ...]:
    """The path of a problem as the ported frameworks name it: without the
    source and, for a body, without the name of the handler parameter."""
    return loc[2:] if loc[:1] == ("body",) else loc[1:]


def bound_of(code: str, ctx: Mapping[str, object] | None) -> object:
    """The limit a bound problem broke, or ``None``."""
    return None if ctx is None else ctx.get(code)
