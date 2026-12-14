"""Read-only UI blocks and their rendering, shared with the admin:
``from hinoki import ui``.

Importing this package reads no file: templates and assets are loaded when
something that renders is built, and components when the application starts.
"""

from hinoki.ui.blocks import (
    Block,
    Children,
    Details,
    Notice,
    Section,
    Stats,
    Table,
    Text,
)
from hinoki.ui.charts import Chart
from hinoki.ui.components import Component, Template, fields
from hinoki.ui.page import Page, PageRenderer
from hinoki.ui.parts import Avatar, Badge, Link, Stat, Tone
from hinoki.ui.templates import TemplateError
from hinoki.ui.themes import THEMES, Theme
from hinoki.ui.uses import Use, check_uses, use

__all__ = [
    "THEMES",
    "Avatar",
    "Badge",
    "Block",
    "Chart",
    "Children",
    "Component",
    "Details",
    "Link",
    "Notice",
    "Page",
    "PageRenderer",
    "Section",
    "Stat",
    "Stats",
    "Table",
    "Template",
    "TemplateError",
    "Text",
    "Theme",
    "Tone",
    "Use",
    "check_uses",
    "fields",
    "use",
]
