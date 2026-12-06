"""Static type narrowing checks for ``is_set`` and ``Unset``."""

from __future__ import annotations

from typing import assert_type

from hinoki import UNSET, Schema, Unset, is_set


class Patch(Schema):
    title: str | Unset = UNSET
    subtitle: str | Unset | None = UNSET
    count: int | Unset = UNSET


def _takes_str(value: str) -> int:
    return len(value)


def narrow_patch(patch: Patch) -> None:
    if is_set(patch.title):
        assert_type(patch.title, str)
        _takes_str(patch.title)
    if is_set(patch.subtitle):
        assert_type(patch.subtitle, str | None)
    if is_set(patch.count):
        assert_type(patch.count, int)
    _takes_str(patch.title)  # type: ignore[arg-type]
