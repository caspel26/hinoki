"""QR codes: the module matrix and a plain SVG of it.

``encode`` picks the smallest version that fits and raises the error correction
level when that costs no size. The data can be a secret (a TOTP URI, an
activation code): no error message or ``repr`` holds it.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Literal, cast

from hinoki import core

__all__ = ["Level", "QrCode", "encode"]

Level = Literal["L", "M", "Q", "H"]

_COLOUR = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?)")
MAX_BORDER = 100  # modules of quiet zone


@dataclasses.dataclass(frozen=True, slots=True)
class QrCode:
    """A square of dark and light modules. ``level`` is the one actually used."""

    size: int
    level: Level
    rows: tuple[tuple[bool, ...], ...] = dataclasses.field(repr=False)

    def module(self, x: int, y: int) -> bool:
        """Whether the module at column ``x``, row ``y`` is dark; outside the
        square it is light."""
        return 0 <= x < self.size and 0 <= y < self.size and self.rows[y][x]

    def svg(
        self, *, border: int = 4, dark: str = "#000000", light: str = "#FFFFFF"
    ) -> str:
        """An SVG document, one unit per module, ``border`` light modules around
        (scanners expect 4). Colours are ``#RGB``, ``#RRGGBB`` or ``#RRGGBBAA``:
        they are written into the document, so anything else is refused."""
        for colour in (dark, light):
            if not _COLOUR.fullmatch(colour):
                raise ValueError("a colour is #RGB, #RRGGBB or #RRGGBBAA")
        if not 0 <= border <= MAX_BORDER:
            raise ValueError(f"the border is 0 to {MAX_BORDER} modules")
        side = self.size + border * 2
        path = "".join(
            f"M{x + border},{y + border}h1v1h-1z"
            for y, row in enumerate(self.rows)
            for x, filled in enumerate(row)
            if filled
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {side} {side}" '
            f'shape-rendering="crispEdges"><rect width="{side}" height="{side}" '
            f'fill="{light}"/><path fill="{dark}" d="{path}"/></svg>'
        )


def _modules(data: str | bytes, level: Level) -> tuple[int, str, bytes]:
    if not isinstance(data, str):
        return core.qr_bytes(data, level)
    try:
        return core.qr_text(data, level)
    except UnicodeEncodeError:  # a lone surrogate; the exception holds the text
        pass
    raise ValueError("the text is not valid Unicode")


def encode(data: str | bytes, level: Level = "M") -> QrCode:
    """The QR code of ``data``; ``ValueError`` when it does not fit. ``level``
    (``L`` < ``M`` < ``Q`` < ``H``) is the least error correction wanted."""
    size, used, modules = _modules(data, level)
    rows = tuple(
        tuple(map(bool, modules[start : start + size]))
        for start in range(0, size * size, size)
    )
    return QrCode(size, cast("Level", used), rows)
