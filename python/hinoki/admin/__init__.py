"""Built-in admin interface: ``from hinoki import admin``.

Shipped in ``hinoki-api`` with explicit mounting and migrations. Importing this
package registers nothing and touches no database.
"""

from hinoki.admin.actions import (
    ActionRequest,
    AuditEntry,
    Choices,
    Download,
    FormError,
    HistorySource,
    Redirect,
)
from hinoki.admin.charts import Chart
from hinoki.admin.confirm import Confirmation, ConfirmContext
from hinoki.admin.core import Admin
from hinoki.admin.detail import DetailPage
from hinoki.admin.exports import StreamDownload, spreadsheet_text
from hinoki.admin.modeladmin import BulkAction, Inline, ModelAdmin, action
from hinoki.admin.outcomes import ActionOutcome, RowIssue
from hinoki.admin.pages import (
    ActionButton,
    ActionForm,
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
    Filter,
    Link,
    Refusal,
    Stat,
    Tab,
    Tone,
)
from hinoki.admin.themes import THEMES, Theme
from hinoki.admin.uploads import File

__all__ = [
    "THEMES",
    "ActionButton",
    "ActionForm",
    "ActionOutcome",
    "ActionRequest",
    "Admin",
    "AuditEntry",
    "Avatar",
    "Badge",
    "Block",
    "BulkAction",
    "Chart",
    "Choices",
    "ConfirmContext",
    "Confirmation",
    "DetailPage",
    "Details",
    "Download",
    "Event",
    "Extra",
    "Fieldset",
    "File",
    "Filter",
    "Form",
    "FormError",
    "HistorySource",
    "Inline",
    "Link",
    "ModelAdmin",
    "Notice",
    "Page",
    "PageRequest",
    "Redirect",
    "Refusal",
    "RowIssue",
    "Section",
    "Stat",
    "Stats",
    "StreamDownload",
    "Tab",
    "Table",
    "Text",
    "Theme",
    "Tone",
    "action",
    "spreadsheet_text",
]
