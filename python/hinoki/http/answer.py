"""Typed answers with a status and headers of their own: ``http.Answer``.

An action that answers more than one status declares the others with
``responses=`` and returns an ``Answer`` for them; the value is checked against
the declared body and rendered like any other result:

    class Ready(Schema):
        status: str

    @http.get("/ready", responses={503: Ready})
    async def ready() -> Ready | http.Answer:
        if await database_up():
            return Ready(status="ok")
        return http.Answer(Ready(status="down"), status=503)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING

from hinoki.http.response import MAX_STATUS, MIN_STATUS, Response, ResponseHeaders
from hinoki.runtime.responses import BODYLESS

if TYPE_CHECKING:
    from hinoki.schema.base import Schema

__all__ = ["Answer", "ResponseSpec"]


class Answer(Response):
    """A typed result with its own status and headers.

    ``status=None`` keeps the action's declared status, where ``value`` must
    match the return annotation; any other status must be declared in the
    action's ``responses=``, and ``value`` must be an instance of the body
    declared there (``None`` for a status without a body). Headers and cookies
    are sent as on a ``Response``. Annotate the action ``-> T | http.Answer``.
    """

    __slots__ = ("chosen", "value")

    def __init__(
        self,
        value: object = None,
        *,
        status: int | None = None,
        headers: ResponseHeaders = (),
    ) -> None:
        items = list(headers.items() if isinstance(headers, Mapping) else headers)
        if any(name.lower() == "content-type" for name, _ in items):
            raise ValueError(
                "Answer headers cannot include Content-Type: the renderer sets it"
            )
        super().__init__(HTTPStatus.OK if status is None else status, b"", items)
        self.chosen = status
        self.value = value


@dataclass(frozen=True, slots=True)
class ResponseSpec:
    """One documented answer of ``responses=``: its body, the headers it sends
    (name to description) and a description. ``body=None`` has no body."""

    body: type[Schema] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    description: str | None = None

    def __post_init__(self) -> None:
        # Local import avoids a circular dependency: hinoki.schema imports hinoki.http.
        from hinoki.schema.base import Schema  # noqa: PLC0415

        body = self.body
        if body is not None and not (
            isinstance(body, type) and issubclass(body, Schema)
        ):
            raise TypeError(
                f"ResponseSpec(body=...) takes a Schema class, got {body!r}"
            )
        names = dict(self.headers)
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in names.items()):
            raise TypeError(
                "ResponseSpec(headers=...) maps header names to descriptions"
            )
        if any(name.lower() == "content-type" for name in names):
            raise ValueError(
                "ResponseSpec(headers=...) cannot include Content-Type: "
                "the renderer sets it"
            )
        object.__setattr__(self, "headers", names)

    def __hash__(self) -> int:
        return hash((self.body, tuple(self.headers.items()), self.description))


def check_responses(
    name: str,
    status: int,
    responses: Mapping[int, type[Schema] | ResponseSpec | None],
) -> tuple[tuple[int, ResponseSpec], ...]:
    """``responses=`` as ``(status, ResponseSpec)`` pairs in status order.
    The declared ``status`` may only add headers or a description."""
    if not isinstance(responses, Mapping):
        raise ValueError(f"{name}: responses=... takes a mapping of status to body")
    found: list[tuple[int, ResponseSpec]] = []
    for code, entry in responses.items():
        if isinstance(code, bool) or not isinstance(code, int):
            raise ValueError(f"{name}: responses=... keys are HTTP statuses")
        if not MIN_STATUS <= code <= MAX_STATUS:
            raise ValueError(f"{name}: invalid HTTP status {code} in responses=")
        spec = entry if isinstance(entry, ResponseSpec) else ResponseSpec(entry)
        if spec.body is not None and code in BODYLESS:
            raise ValueError(f"{name}: status {code} cannot have a body")
        if code == status and spec.body is not None:
            raise ValueError(
                f"{name}: the body of the declared status {code} is the return "
                "annotation; responses= may only add its headers or description"
            )
        found.append((code, spec))
    return tuple(sorted(found, key=lambda pair: pair[0]))
