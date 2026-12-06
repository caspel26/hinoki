"""Static type narrowing checks for ``UNSET`` and ``Unset``."""

from __future__ import annotations

from typing import Literal, assert_type

from hinoki import UNSET, Schema, Unset


class Patch(Schema):
    title: str | Unset = UNSET
    subtitle: str | Unset | None = UNSET
    count: int | Unset = UNSET


def _takes_str(value: str) -> int:
    return len(value)


def narrow_patch(patch: Patch) -> None:
    if patch.title is not UNSET:
        assert_type(patch.title, str)
        _takes_str(patch.title)
    else:
        assert_type(patch.title, Literal[Unset._SENTINEL])

    if patch.count is not UNSET:
        assert_type(patch.count, int)

    if patch.subtitle is UNSET:
        return
    assert_type(patch.subtitle, str | None)
    _takes_str(patch.title)  # type: ignore[arg-type]
