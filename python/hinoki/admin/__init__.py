"""Built-in admin interface: ``from hinoki import admin``.

Shipped in ``hinoki-api`` with explicit mounting and migrations. Importing this
package registers nothing and touches no database.
"""

from hinoki.admin.actions import (
    ActionRequest,
    AuditEntry,
    Download,
    FormError,
    Redirect,
)
from hinoki.admin.core import Admin
from hinoki.admin.detail import DetailPage
from hinoki.admin.modeladmin import BulkAction, Inline, ModelAdmin, action
from hinoki.admin.pages import (
    ActionButton,
    Block,
    Details,
    Form,
    Notice,
    Page,
    PageRequest,
    Section,
    Stats,
    Table,
    Text,
)
from hinoki.admin.parts import (
    Avatar,
    Badge,
    Event,
    Extra,
    Fieldset,
    Link,
    Refusal,
    Stat,
    Tab,
    Tone,
)
from hinoki.admin.themes import THEMES, Theme

__all__ = [
    "THEMES",
    "ActionButton",
    "ActionRequest",
    "Admin",
    "AuditEntry",
    "Avatar",
    "Badge",
    "Block",
    "BulkAction",
    "DetailPage",
    "Details",
    "Download",
    "Event",
    "Extra",
    "Fieldset",
    "Form",
    "FormError",
    "Inline",
    "Link",
    "ModelAdmin",
    "Notice",
    "Page",
    "PageRequest",
    "Redirect",
    "Refusal",
    "Section",
    "Stat",
    "Stats",
    "Tab",
    "Table",
    "Text",
    "Theme",
    "Tone",
    "action",
]
