"""The admin's template engine and assets, which live in ``hinoki.ui.templates``."""

from __future__ import annotations

from hinoki.ui.templates import (
    ASSETS,
    Raw,
    TemplateError,
    Templates,
    TemplatesDirectory,
    component_names,
    escape,
    placeholders,
)

UI = ASSETS  # the built-in components, stylesheet, script and icons

__all__ = [
    "UI",
    "Raw",
    "TemplateError",
    "Templates",
    "TemplatesDirectory",
    "component_names",
    "escape",
    "placeholders",
]
