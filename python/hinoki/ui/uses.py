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

import ast
import inspect
import os
import re
import textwrap
import types
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hinoki.ui.blocks import Block
from hinoki.ui.templates import (
    PageProblem,
    TemplateError,
    Templates,
    check_use,
    shown,
    suggestion,
)

if TYPE_CHECKING:  # page imports Use: a runtime import would be circular
    from hinoki.ui.page import PageRenderer

type UseTarget = types.ModuleType | Callable[..., Any] | str | os.PathLike[str]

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


def _source_units(target: UseTarget) -> list[tuple[str, str, int]]:
    """Return ``(file_label, source_text, line_offset)`` units for ``target``."""
    if isinstance(target, str | os.PathLike):
        path = Path(target)
        if path.is_dir():
            return [
                (shown(p), p.read_text(encoding="utf-8"), 0)
                for p in sorted(path.rglob("*.py"))
            ]
        return [(shown(path), path.read_text(encoding="utf-8"), 0)]
    if isinstance(target, types.ModuleType):
        src_file = inspect.getsourcefile(target)
        if src_file is None:
            msg = f"cannot locate source file for module {target.__name__!r}"
            raise ValueError(msg)
        path = Path(src_file)
        return [(shown(path), path.read_text(encoding="utf-8"), 0)]
    lines, start = inspect.getsourcelines(target)
    src_file = inspect.getsourcefile(target)
    label = (
        shown(Path(src_file))
        if src_file is not None
        else str(getattr(target, "__name__", "<callable>"))
    )
    return [(label, textwrap.dedent("".join(lines)), start - 1)]


def _is_use_call(node: ast.Call) -> bool:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr == "use"
    return isinstance(node.func, ast.Name) and node.func.id == "use"


def _check_call(
    node: ast.Call,
    file: str,
    line_offset: int,
    templates: Templates,
    all_names: frozenset[str],
) -> list[PageProblem]:
    first = node.args[0] if node.args else None
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return []
    name = first.value
    line = node.lineno + line_offset
    col = node.col_offset + 1
    if not COMPONENT_NAME.fullmatch(name):
        return [
            (
                file,
                "invalid_component_name",
                line,
                col,
                f"ui.use({name!r}): a component name starts with an uppercase letter "
                "and holds letters and digits, such as 'Badge'",
            )
        ]
    params = templates.parameters(name)
    if params is None:
        return [
            (
                file,
                "unknown_component",
                line,
                col,
                f"ui.use({name!r}): no component named {name}"
                f"{suggestion(name, all_names)}",
            )
        ]
    return _check_call_keywords(node, file, line, col, name, params)


def _check_call_keywords(
    node: ast.Call,
    file: str,
    line: int,
    col: int,
    name: str,
    params: dict[str, bool],
) -> list[PageProblem]:
    problems: list[PageProblem] = []
    given: set[str] = set()
    has_unpack = False
    for kw in node.keywords:
        if kw.arg is None:
            has_unpack = True
            continue
        given.add(kw.arg)
        if kw.arg not in params:
            problems.append(
                (
                    file,
                    "unknown_parameter",
                    line,
                    col,
                    f"ui.use({name!r}, {kw.arg}=...): {name} has no parameter "
                    f"{kw.arg}{suggestion(kw.arg, params)}",
                )
            )
    if not has_unpack:
        for param, required in params.items():
            if required and param not in given:
                problems.append(
                    (
                        file,
                        "missing_parameter",
                        line,
                        col,
                        f"ui.use({name!r}): missing required parameter {param!r}",
                    )
                )
    return problems


def _resolve_templates(renderer: PageRenderer | Templates) -> Templates:
    if isinstance(renderer, Templates):
        renderer.prepare()
        return renderer
    renderer.prepare()
    return renderer.prepared.templates


def check_uses(target: UseTarget, renderer: PageRenderer | Templates) -> None:
    """Deterministically verify every literal ``ui.use(...)`` call in ``target``
    (a module, callable, ``.py`` file or directory) against ``renderer`` without
    relying on a live WeakSet. Raises ``TemplateError`` with all problems."""
    templates = _resolve_templates(renderer)
    all_names = templates.prepare().names
    problems: list[PageProblem] = []
    for file, source, line_offset in _source_units(target):
        tree = ast.parse(source, filename=file)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_use_call(node):
                problems.extend(
                    _check_call(node, file, line_offset, templates, all_names)
                )
    if problems:
        file, _, line, col, message = problems[0]
        where = f"{file}:{line}:{col}" if line else file
        raise TemplateError(f"{where}: {message}", problems=problems)


__all__ = ["Use", "UseTarget", "check_uses", "use"]
