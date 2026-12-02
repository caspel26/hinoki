"""Stable original -> Python name records.

The manifest keeps every name the generator chose. A re-run reuses each recorded
name and gives only new originals a fresh one, so a name that a hand-owned file
refers to never moves to another class.
"""

from __future__ import annotations

import keyword
from collections.abc import Callable, Collection
from typing import Any

from hinoki.openapiimport.spec import SpecError

MAX_RECORDED = 100_000
MAX_IDENTIFIER = 80


class NameBook:
    def __init__(self, recorded: dict[str, dict[str, str]] | None = None) -> None:
        self.maps: dict[str, dict[str, str]] = {
            scope: dict(mapping) for scope, mapping in (recorded or {}).items()
        }

    def get(
        self,
        scope: str,
        original: str,
        make: Callable[[set[str]], str],
        reserved: Collection[str] = (),
    ) -> str:
        """The recorded name of ``original`` in ``scope``, else ``make(taken)``.
        ``reserved`` holds names no generator run records in this scope."""
        mapping = self.maps.setdefault(scope, {})
        if original in mapping:
            if mapping[original] in reserved:
                raise SpecError(
                    f"the manifest records the reserved name {mapping[original]!r}"
                )
            return mapping[original]
        name = make(set(mapping.values()))
        mapping[original] = name
        return name

    def used(self) -> dict[str, dict[str, str]]:
        return {
            scope: dict(sorted(m.items())) for scope, m in sorted(self.maps.items())
        }


def valid_name(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isidentifier()
        and value.isascii()
        and not keyword.iskeyword(value)
        and len(value) <= MAX_IDENTIFIER
    )


def refuse_repeats(mapping: dict[str, str]) -> None:
    seen: set[str] = set()
    for name in mapping.values():
        if name in seen:
            raise ValueError(f"a scope records the name {name!r} twice")
        seen.add(name)


def recorded_names(raw: Any) -> dict[str, dict[str, str]]:
    """Names read back from a manifest file, checked: a tampered file cannot
    put anything but an identifier into generated source."""
    if not isinstance(raw, dict) or len(raw) > MAX_RECORDED:
        raise ValueError("names must be an object")
    checked: dict[str, dict[str, str]] = {}
    for scope, mapping in raw.items():
        if not isinstance(mapping, dict) or not isinstance(scope, str):
            raise ValueError("names must map scopes to objects")
        for original, name in mapping.items():
            if not isinstance(original, str) or not valid_name(name):
                raise ValueError(f"the recorded name {name!r} is not an identifier")
        refuse_repeats(mapping)
        checked[scope] = dict(mapping)
    return checked
