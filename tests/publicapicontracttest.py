"""Public API surface, reference directive and example import contract checks."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import hinoki
from hinoki import rules

PACKAGES = (
    "hinoki",
    "hinoki.http",
    "hinoki.schema",
    "hinoki.auth",
    "hinoki.parsers",
    "hinoki.renderers",
    "hinoki.resources",
    "hinoki.routing",
    "hinoki.ratelimit",
    "hinoki.modules",
    "hinoki.runtime",
    "hinoki.db",
    "hinoki.orm",
    "hinoki.admin",
    "hinoki.mail",
    "hinoki.cache",
    "hinoki.crypto",
    "hinoki.qr",
    "hinoki.images",
    "hinoki.phone",
    "hinoki.idempotency",
    "hinoki.jobs",
    "hinoki.sessions",
    "hinoki.storage",
    "hinoki.tracing",
    "hinoki.ui",
)
TOP_LEVEL_EXPORTS = {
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
    "rules",
    "settings",
}
RESOURCES_EXPORTS = {
    "AuditEvent",
    "AuditMixin",
    "OwnedMixin",
    "SoftDeleteMixin",
    "TenantMixin",
    "Crud",
    "CrudAccess",
    "CrudErrors",
    "CrudFailure",
    "CrudDeclaration",
    "RowScope",
    "UserLookup",
    "all_rows",
    "caller_id",
    "crud",
    "from_user",
    "lookup_user",
    "own_rows",
    "owned_by",
}
FROZEN_EXPORTS = {
    "hinoki.http": {
        "Answer",
        "CloseCode",
        "Cors",
        "Deferred",
        "Event",
        "EventStream",
        "File",
        "Form",
        "HTML",
        "Middleware",
        "MiddlewareRequest",
        "Next",
        "Query",
        "Redirect",
        "Request",
        "Response",
        "ResponseSpec",
        "Static",
        "Stream",
        "UploadedFile",
        "WebSocket",
        "WebSocketClosed",
        "XML",
        "delete",
        "get",
        "patch",
        "post",
        "put",
        "query",
        "set_cookie",
        "websocket",
    },
    "hinoki.db": {
        "Atomic",
        "AtomicScope",
        "CheckViolation",
        "Database",
        "DatabaseError",
        "DatabaseModule",
        "Deadlock",
        "ForeignKeyViolation",
        "LockNotAvailable",
        "NoTransaction",
        "NotNullViolation",
        "UniqueViolation",
        "atomic",
        "check",
        "indexed",
        "ordered_by",
        "soft_delete",
        "table",
        "timestamps",
        "track_status",
        "unique",
    },
    "hinoki.orm": {
        "Aggregate",
        "Avg",
        "CascadeTooLarge",
        "Change",
        "Count",
        "F",
        "GroupedQuerySet",
        "LinkChange",
        "LinkKey",
        "LinkSet",
        "Loading",
        "ManyToMany",
        "Max",
        "Min",
        "Model",
        "OnDelete",
        "ProtectedError",
        "Q",
        "QuerySet",
        "Related",
        "Relation",
        "SoftDeleteModel",
        "StatusTrack",
        "Sum",
        "TimestampedModel",
        "TruncDay",
        "TruncHour",
        "UUIDModel",
        "current_database",
        "field",
        "foreign_key",
        "indexed",
        "many_to_many",
        "ordered_by",
        "pk",
        "soft_delete",
        "table",
        "timestamps",
        "track_status",
        "unique",
        "urlsafe_token",
        "use_database",
        "uuid7",
        "uuid_pk",
    },
    "hinoki.admin": {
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
        "THEMES",
        "Tab",
        "Table",
        "Text",
        "Theme",
        "Tone",
        "action",
        "spreadsheet_text",
    },
}
REGISTRATION_PATHS = (
    "hinoki.admin.users.models",
    "hinoki.admin.users.migrations",
    "hinoki.idempotency_store.models",
    "hinoki.idempotency_store.migrations",
    "hinoki.jobs_store.models",
    "hinoki.jobs_store.migrations",
    "hinoki.ratelimit_store.models",
    "hinoki.ratelimit_store.migrations",
    "hinoki.cache.migrations_path",
)


def _resolve_target(target: str) -> object | None:
    parts = target.split(".")
    for split in range(len(parts), 0, -1):
        module_name = ".".join(parts[:split])
        try:
            obj: object = importlib.import_module(module_name)
            for attr in parts[split:]:
                obj = getattr(obj, attr)
        except (ImportError, AttributeError):
            continue
        return obj
    return None


def test_core_packages_export_all_declared_symbols_without_legacy_leaks() -> None:
    assert set(hinoki.__all__) == TOP_LEVEL_EXPORTS
    assert set(dir(hinoki)) >= TOP_LEVEL_EXPORTS
    resources_mod = importlib.import_module("hinoki.resources")
    assert set(resources_mod.__all__) == RESOURCES_EXPORTS
    for package_name, frozen in FROZEN_EXPORTS.items():
        exports = importlib.import_module(package_name).__all__
        assert len(exports) == len(set(exports)), f"{package_name} repeats a name"
        assert set(exports) == frozen, f"{package_name} __all__ changed"
    for package_name in PACKAGES:
        module = importlib.import_module(package_name)
        exports = getattr(module, "__all__", ())
        assert exports, f"{package_name} has an empty __all__"
        assert "Reply" not in exports
        assert not hasattr(module, "Reply")
        for symbol in exports:
            assert hasattr(module, symbol), f"{package_name}.{symbol} is missing"


def test_rule_families_are_available_only_from_the_rules_namespace() -> None:
    families = {"Actions", "Imports", "Models", "Schemas", "Transactions"}
    assert "rules" in hinoki.__all__
    assert not families.intersection(hinoki.__all__)
    assert all(hasattr(rules, name) for name in families)
    assert all(not hasattr(hinoki, name) for name in families)


def test_every_reference_directive_resolves_to_a_real_object() -> None:
    ref_dir = Path(__file__).resolve().parents[1] / "docs" / "reference"
    checked = 0
    for markdown in sorted(ref_dir.glob("*.md")):
        for line in markdown.read_text(encoding="utf-8").splitlines():
            if not line.startswith("::: "):
                continue
            target = line[4:].strip()
            checked += 1
            assert _resolve_target(target) is not None, (
                f"{markdown.name}: broken reference target {target!r}"
            )
    assert checked > 0


def _hinoki_imports(source: Path) -> list[tuple[str, str]]:
    tree = ast.parse(source.read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("hinoki")
        ):
            found.extend(
                (node.module, alias.name) for alias in node.names if alias.name != "*"
            )
    return found


def test_every_example_hinoki_import_resolves() -> None:
    examples_dir = Path(__file__).resolve().parents[1] / "examples"
    imports = [
        item
        for source in sorted(examples_dir.rglob("*.py"))
        for item in _hinoki_imports(source)
    ]
    assert imports
    for module_name, symbol in imports:
        module = importlib.import_module(module_name)
        if not hasattr(module, symbol):
            importlib.import_module(f"{module_name}.{symbol}")


def test_promised_registration_paths_resolve() -> None:
    for target in REGISTRATION_PATHS:
        assert _resolve_target(target) is not None, (
            f"promised registration path {target!r} did not resolve"
        )
