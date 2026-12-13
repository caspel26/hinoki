"""Template-only components from Python: ``ui.use("Pill", href=..., label=...)``.

``ui.use`` returns a ``ui.Use`` block, placed like any other block. The
renderer that places it resolves the component through its own levels (its
``templates=`` directory, the app's templates directory, the built-ins), so
the same call may render another template under another renderer.

A value that is a ``ui.Block``, or a list or tuple of them, and every value
given as ``children``, is rendered by Hinoki and placed as html; any other
value is data, escaped where the template places it (a ``Raw`` included).
"""

from __future__ import annotations

import re
import types
from collections.abc import Mapping

from hinoki.ui.blocks import Block
from hinoki.ui.templates import check_use

COMPONENT_NAME = re.compile(r"[A-Z][A-Za-z0-9]*")


class Use(Block):
    """A component to render by name, with its values: what ``ui.use`` returns."""

    __slots__ = ("name", "values")

    def __init__(self, name: str, values: Mapping[str, object]) -> None:
        self.name = name
        self.values: Mapping[str, object] = types.MappingProxyType(dict(values))

    def __repr__(self) -> str:
        given = "".join(f", {key}=..." for key in self.values)
        return f"ui.use({self.name!r}{given})"


def use(name: str, /, **values: object) -> Use:
    """The component ``name`` with ``values``, as a block.

    The names are checked now against every renderer prepared in this
    process: an unknown component or a parameter no renderer's component
    takes raises ``TypeError``. The values are checked when a renderer places
    the block."""
    if not isinstance(name, str) or not COMPONENT_NAME.fullmatch(name):
        raise ValueError(
            f"ui.use({name!r}): a component name starts with an uppercase letter "
            "and holds letters and digits, such as 'Badge'"
        )
    check_use(name, values)
    return Use(name, values)


__all__ = ["Use", "use"]
