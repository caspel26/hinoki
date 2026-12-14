"""Markers that say where a ``Schema`` parameter reads its values from.

A plain ``Schema`` parameter is a strict JSON body. ``Form[Signup]`` reads the
same ``Schema`` from a text source, a form, and converts text to the declared
scalar types first (``"2"`` for an ``int``); the ``Schema`` itself stays strict.
"""

import dataclasses
from collections.abc import Callable
from typing import Annotated, TypeVar

from hinoki.errors import ValidationError

__all__ = ["XML", "Deferred", "Form", "Query"]

S = TypeVar("S")


@dataclasses.dataclass(frozen=True, slots=True)
class TextSource:
    """The kind of text source an annotated ``Schema`` parameter reads."""

    kind: str


Form = Annotated[S, TextSource("form")]
"""``Form[Signup]``: a ``Schema`` read from a form body, with its text values
converted to the types the ``Schema`` declares."""

XML = Annotated[S, TextSource("xml")]
"""``XML[Order]``: a ``Schema`` read from an ``application/xml`` body (see
``XMLParser``), with its text values converted to the types the ``Schema``
declares."""

Query = Annotated[S, TextSource("query")]
"""``Query[Filters]``: a ``Schema`` read from the whole query string, with its
text values converted to the types the ``Schema`` declares. A repeated key fills
a ``list`` field."""


class Deferred[S]:
    """``Deferred[Order]``: a ``Schema`` body the action judges itself.

    Access, path and query are handled before the action runs, but the body is
    neither parsed nor checked until ``value()``, so the action can look up the
    row first and answer ``404`` or ``403`` before any body problem. A failure
    answers as an eager body problem does, through ``input_errors=``."""

    __slots__ = ("_check", "_translate", "_value")

    def __init__(self, check: Callable[[], S]) -> None:
        self._check = check
        self._translate: Callable[[ValidationError], Exception] | None = None
        self._value: S | None = None

    def translate_with(self, translate: Callable[[ValidationError], Exception]) -> None:
        """Set how a body problem is answered; the request pipeline calls it."""
        self._translate = translate

    def value(self) -> S:
        """The checked body, raising what an eager body problem would answer."""
        if self._value is None:
            try:
                self._value = self._check()
            except ValidationError as exc:
                mapped = exc if self._translate is None else self._translate(exc)
                if mapped is exc:
                    raise
                raise mapped from exc
        return self._value
