"""Hinoki: a typed Python API framework with a native Rust core."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from hinoki.core import core_version

if TYPE_CHECKING:
    from hinoki import errors, http, rules, settings
    from hinoki.api import API
    from hinoki.app import Hinoki
    from hinoki.auth import Access, Caller, Public
    from hinoki.resources import crud
    from hinoki.routing import Includable, Mount, RouteGroup
    from hinoki.schema import UNSET, Field, Schema, Unset, is_set

__version__ = core_version()

__all__ = [
    "API",
    "UNSET",
    "Access",
    "Caller",
    "Field",
    "Hinoki",
    "Includable",
    "Mount",
    "Public",
    "RouteGroup",
    "Schema",
    "Unset",
    "__version__",
    "crud",
    "errors",
    "http",
    "is_set",
    "rules",
    "settings",
]

_EXPORTS: dict[str, tuple[str, str | None]] = {
    "API": ("hinoki.api", "API"),
    "UNSET": ("hinoki.schema", "UNSET"),
    "Access": ("hinoki.auth", "Access"),
    "Caller": ("hinoki.auth", "Caller"),
    "Field": ("hinoki.schema", "Field"),
    "Hinoki": ("hinoki.app", "Hinoki"),
    "Includable": ("hinoki.routing", "Includable"),
    "Mount": ("hinoki.routing", "Mount"),
    "Public": ("hinoki.auth", "Public"),
    "RouteGroup": ("hinoki.routing", "RouteGroup"),
    "Schema": ("hinoki.schema", "Schema"),
    "Unset": ("hinoki.schema", "Unset"),
    "crud": ("hinoki.resources", "crud"),
    "errors": ("hinoki.errors", None),
    "http": ("hinoki.http", None),
    "is_set": ("hinoki.schema", "is_set"),
    "rules": ("hinoki.rules", None),
    "settings": ("hinoki.settings", None),
}


if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        target = _EXPORTS.get(name)
        if target is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        module_name, attr_name = target
        module = importlib.import_module(module_name)
        value = module if attr_name is None else getattr(module, attr_name)
        globals()[name] = value
        return value

    def __dir__() -> list[str]:
        return sorted({*globals(), *__all__})
