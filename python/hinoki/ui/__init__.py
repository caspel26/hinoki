"""Read-only UI blocks and their rendering, shared with the admin:
``from hinoki import ui``.

Importing this package reads no file: templates and assets are loaded when
something that renders is built.
"""

from hinoki.ui.blocks import Block, Details, Notice, Section, Stats, Table, Text
from hinoki.ui.charts import Chart
from hinoki.ui.page import Page, PageRenderer
from hinoki.ui.parts import Avatar, Badge, Link, Stat, Tone
from hinoki.ui.templates import TemplateError
from hinoki.ui.themes import THEMES, Theme

__all__ = [
    "THEMES",
    "Avatar",
    "Badge",
    "Block",
    "Chart",
    "Details",
    "Link",
    "Notice",
    "Page",
    "PageRenderer",
    "Section",
    "Stat",
    "Stats",
    "Table",
    "TemplateError",
    "Text",
    "Theme",
    "Tone",
]
