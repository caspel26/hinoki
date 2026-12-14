"""Runnable Voucher Import admin example.

Demonstrates combining ``form=``, ``UploadedFile`` upload, server-side preview
(``confirm=``), signed single-use confirmation, ``return_to`` list state
preservation, partial CSV results, and transactional audit in a single
``@site.action``, alongside native ``revoke`` / ``unredeem`` row confirmations.

Run locally::

    uv run python examples/admin_vouchers_import.py
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
import os
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

from hinoki import Access, Field, Hinoki, Schema, admin
from hinoki.admin.modeladmin import ModelAdmin
from hinoki.admin.site import safe_admin_path
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.db import Database, DatabaseModule
from hinoki.http import UploadedFile
from hinoki.orm import Model, pk
from hinoki.settings import AppSettings

CsvFile = Annotated[UploadedFile, admin.File(max_bytes=512_000, accept=(".csv",))]
MAX_PREVIEW_ROWS = 20
CODE_CHUNK_SIZE = 200


def _default_secret() -> str:
    # Read from env when set; generate an ephemeral key for local demo runs.
    return os.environ.get("VOUCHERS_ADMIN_SECRET") or secrets.token_urlsafe(32)


class Voucher(Model, table="demo_vouchers"):
    """One promotional voucher managed in the admin."""

    id: UUID = pk(default_factory=uuid4)
    code: str
    campaign: str
    discount_cents: int
    status: str = "active"
    note: str = ""


class VoucherAudit(Model, table="demo_voucher_audits"):
    """Structured audit log persisted inside the action's transaction."""

    id: UUID = pk(default_factory=uuid4)
    action: str
    actor: str
    target_type: str
    target_id: str
    summary: str
    occurred_at: datetime
    metadata_json: str = "{}"


class DemoAuth(BaseAuth[str]):
    """Header/default demo auth so the example works without a login step."""

    async def authenticate(self, credentials: Credentials) -> Caller[str]:
        user = credentials.headers.get("x-user", "operator")
        perms_raw = credentials.headers.get("x-perms")
        perms = set(perms_raw.split(",")) if perms_raw is not None else {"*"}
        return Caller(id=user, user=user, permissions=perms)


class ImportVouchersForm(Schema):
    """Form inputs combined with the CSV upload."""

    campaign: Annotated[str, Field(min_length=2, max_length=60)]
    note: Annotated[str, Field(max_length=120)] = ""


@dataclasses.dataclass(frozen=True, slots=True)
class PlannedVoucher:
    code: str
    discount_cents: int
    note: str


@dataclasses.dataclass(frozen=True, slots=True)
class ImportPlan:
    valid: tuple[PlannedVoucher, ...]
    duplicates: tuple[str, ...]
    invalid: tuple[tuple[int, str, str], ...]


def _parse_voucher_row(
    row_num: int,
    row: dict[str, str],
    existing: set[str],
    seen_in_csv: set[str],
) -> tuple[PlannedVoucher | None, str | None, tuple[int, str, str] | None]:
    code = (row.get("code") or "").strip().upper()
    raw_discount = (row.get("discount_cents") or "").strip()
    note = (row.get("note") or "").strip()
    bad: tuple[int, str, str] | None = None
    dup: str | None = None
    planned: PlannedVoucher | None = None
    if not code:
        bad = (row_num, "(empty)", "Missing voucher code")
    else:
        try:
            discount = int(raw_discount)
        except ValueError:
            bad = (row_num, code, f"Invalid discount {raw_discount!r}")
        else:
            if discount <= 0:
                bad = (row_num, code, "Discount must be positive")
            elif code in existing or code in seen_in_csv:
                dup = code
            else:
                seen_in_csv.add(code)
                planned = PlannedVoucher(code=code, discount_cents=discount, note=note)
    return planned, dup, bad


def _plan_voucher_import(file: UploadedFile, existing_codes: set[str]) -> ImportPlan:
    try:
        text = file.content.decode("utf-8")
    except UnicodeDecodeError:
        raise admin.FormError({"file": "The CSV file must be valid UTF-8."}) from None

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or not {"code", "discount_cents"}.issubset(
        {name.strip() for name in reader.fieldnames}
    ):
        raise admin.FormError(
            {"file": "CSV must include 'code' and 'discount_cents' columns."}
        )

    valid: list[PlannedVoucher] = []
    duplicates: list[str] = []
    invalid: list[tuple[int, str, str]] = []
    seen_in_csv: set[str] = set()
    for row_num, raw_row in enumerate(reader, start=2):
        planned, dup, bad = _parse_voucher_row(
            row_num, raw_row, existing_codes, seen_in_csv
        )
        if planned is not None:
            valid.append(planned)
        elif dup is not None:
            duplicates.append(dup)
        elif bad is not None:
            invalid.append(bad)
    return ImportPlan(
        valid=tuple(valid), duplicates=tuple(duplicates), invalid=tuple(invalid)
    )


def _csv_codes(file: UploadedFile) -> list[str]:
    try:
        text = file.content.decode("utf-8")
    except UnicodeDecodeError:
        return []
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "code" not in {
        name.strip() for name in reader.fieldnames
    }:
        return []
    codes: list[str] = []
    for raw_row in reader:
        row = {(k or "").strip(): (v or "").strip() for k, v in raw_row.items()}
        code = row.get("code", "").upper()
        if code:
            codes.append(code)
    return list(dict.fromkeys(codes))


async def _existing_voucher_codes(file: UploadedFile) -> set[str]:
    codes = _csv_codes(file)
    found: set[str] = set()
    for start in range(0, len(codes), CODE_CHUNK_SIZE):
        chunk = codes[start : start + CODE_CHUNK_SIZE]
        rows = await Voucher.filter(code__in=chunk)
        found.update(v.code for v in rows)
    return found


def _preview_table_rows(plan: ImportPlan) -> list[list[object]]:
    valid_rows: list[list[object]] = [
        [
            item.code,
            f"{item.discount_cents} cents",
            admin.Badge("Import", admin.Tone.OK),
            item.note or "-",
        ]
        for item in plan.valid[:MAX_PREVIEW_ROWS]
    ]
    dup_rows: list[list[object]] = [
        [
            code,
            "-",
            admin.Badge("Duplicate (skipped)", admin.Tone.WARN),
            "Already exists or repeated in CSV",
        ]
        for code in plan.duplicates[:MAX_PREVIEW_ROWS]
    ]
    invalid_rows: list[list[object]] = [
        [
            code,
            f"Row {row_num}",
            admin.Badge("Invalid (skipped)", admin.Tone.DANGER),
            reason,
        ]
        for row_num, code, reason in plan.invalid[:MAX_PREVIEW_ROWS]
    ]
    return [*valid_rows, *dup_rows, *invalid_rows]


def _register_row_actions(site: admin.Admin) -> None:
    """Register native confirmed row actions (revoke / unredeem)."""

    async def confirm_revoke(
        context: admin.ConfirmContext[Voucher],
    ) -> admin.Confirmation:
        voucher = await context.row(Voucher, context.params["key"], "change")
        return admin.Confirmation(
            f"Revoke {voucher.code}",
            f"Revoke voucher {voucher.code} from campaign {voucher.campaign}?",
        )

    @site.action(
        "/vouchers-ops/{key}/revoke",
        permission="vouchers:change",
        confirm=confirm_revoke,
        notices={"revoked": "Voucher revoked."},
        audit="vouchers.revoke",
    )
    async def revoke_voucher(
        action: admin.ActionRequest[None], key: UUID
    ) -> admin.Redirect:
        voucher = await action.row(Voucher, key, "change")
        if voucher.status == "revoked":
            raise admin.Refusal("Voucher is already revoked.")
        voucher.status = "revoked"
        await voucher.asave()
        action.audit(
            target_type="voucher",
            target_id=str(voucher.id),
            summary=f"Revoked voucher {voucher.code}",
            metadata={"code": voucher.code},
        )
        return admin.Redirect(
            to=action.return_to(action.admin_url("vouchers")),
            notice="revoked",
        )

    async def confirm_unredeem(
        context: admin.ConfirmContext[Voucher],
    ) -> admin.Confirmation:
        voucher = await context.row(Voucher, context.params["key"], "change")
        return admin.Confirmation(
            f"Unredeem {voucher.code}",
            f"Restore voucher {voucher.code} back to active?",
        )

    @site.action(
        "/vouchers-ops/{key}/unredeem",
        permission="vouchers:change",
        confirm=confirm_unredeem,
        notices={"unredeemed": "Voucher restored to active."},
        audit="vouchers.unredeem",
    )
    async def unredeem_voucher(
        action: admin.ActionRequest[None], key: UUID
    ) -> admin.Redirect:
        voucher = await action.row(Voucher, key, "change")
        if voucher.status != "redeemed":
            raise admin.Refusal("Only redeemed vouchers can be unredeemed.")
        voucher.status = "active"
        await voucher.asave()
        action.audit(
            target_type="voucher",
            target_id=str(voucher.id),
            summary=f"Unredeemed voucher {voucher.code}",
            metadata={"code": voucher.code},
        )
        return admin.Redirect(
            to=action.return_to(action.admin_url("vouchers")),
            notice="unredeemed",
        )


def _register_import_flow(site: admin.Admin) -> None:
    """Register the import page and combined form+upload+preview+confirm action."""

    @site.page(
        "/vouchers-import",
        title="Import vouchers",
        nav_group="Operations",
        icon="upload",
        permission="vouchers:add",
    )
    async def vouchers_import_page(page: admin.PageRequest[None]) -> admin.Page:
        raw_back = page.request.GET.get("return_to", "")
        back = safe_admin_path(page.admin_url(), raw_back) or page.admin_url("vouchers")
        return admin.Page(
            admin.Section(
                "Upload voucher CSV",
                admin.Text("Columns required: code, discount_cents, note (optional)."),
                page.action_form(
                    import_vouchers,
                    ImportVouchersForm,
                    submit="Preview import",
                    return_to=back,
                ),
            ),
            admin.Link("Back to vouchers", back),
            subtitle="Preview valid, duplicate, and invalid rows before committing.",
        )

    async def preview_voucher_import(
        context: admin.ConfirmContext[Any],
    ) -> admin.Confirmation:
        data: ImportVouchersForm = context.data
        file = context.files["file"]
        assert file is not None  # noqa: S101 - required upload parameter
        existing = await _existing_voucher_codes(file)
        plan = _plan_voucher_import(file, existing)
        summary_stats = admin.Stats(
            admin.Stat("Ready to import", len(plan.valid), tone=admin.Tone.OK),
            admin.Stat("Duplicates", len(plan.duplicates), tone=admin.Tone.WARN),
            admin.Stat("Invalid", len(plan.invalid), tone=admin.Tone.DANGER),
        )
        preview_table = admin.Table(
            ("Code", "Discount", "Outcome", "Detail"),
            _preview_table_rows(plan),
            empty="The CSV file contained no data rows.",
        )
        can_apply = bool(plan.valid)
        body = (
            f"Import {len(plan.valid)} vouchers into campaign {data.campaign!r}? "
            f"{len(plan.duplicates)} duplicates and {len(plan.invalid)} invalid "
            "rows will be skipped."
            if can_apply
            else "No valid vouchers found to import."
        )
        return admin.Confirmation(
            title=f"Preview import: {data.campaign}",
            body=body,
            blocks=(summary_stats, preview_table),
            submit=f"Import {len(plan.valid)} vouchers" if can_apply else "Confirm",
            tone=admin.Tone.ACCENT,
            can_confirm=can_apply,
        )

    @site.action(
        "/vouchers-import/run",
        permission="vouchers:add",
        form=ImportVouchersForm,
        confirm=preview_voucher_import,
        audit="vouchers.import",
    )
    async def import_vouchers(
        action: admin.ActionRequest[ImportVouchersForm],
        file: CsvFile,
    ) -> admin.Redirect:
        assert action.data is not None  # noqa: S101 - validated form schema
        existing = await _existing_voucher_codes(file)
        plan = _plan_voucher_import(file, existing)
        if not plan.valid:
            raise admin.Refusal("No valid vouchers remain to import.")
        for item in plan.valid:
            note = item.note or action.data.note
            await Voucher.acreate(
                code=item.code,
                campaign=action.data.campaign,
                discount_cents=item.discount_cents,
                status="active",
                note=note,
            )
        action.audit(
            target_type="voucher-batch",
            target_id=action.data.campaign,
            summary=(
                f"Imported {len(plan.valid)} vouchers for {action.data.campaign} "
                f"(skipped {len(plan.duplicates)} duplicates, "
                f"{len(plan.invalid)} invalid)"
            ),
            metadata={
                "campaign": action.data.campaign,
                "imported": len(plan.valid),
                "duplicates": len(plan.duplicates),
                "invalid": len(plan.invalid),
            },
        )
        dest = action.return_to(action.admin_url("vouchers"))
        return admin.Redirect(
            to=dest,
            outcome=admin.ActionOutcome(
                f"Imported {len(plan.valid)} vouchers for {action.data.campaign}.",
                {
                    "Imported": len(plan.valid),
                    "Duplicates": len(plan.duplicates),
                    "Invalid": len(plan.invalid),
                },
                tuple(
                    admin.RowIssue(row, f"{code}: {reason}")
                    for row, code, reason in plan.invalid
                ),
            ),
        )


def build_voucher_import_app(
    db_url: str,
    *,
    secret: str | None = None,
    seed_on_startup: bool = False,
    stage_dir: str | None = None,
    allowed_hosts: tuple[str, ...] | None = None,
) -> Hinoki:
    """Build the Hinoki application with the voucher admin."""
    resolved_secret = secret if secret is not None else _default_secret()
    if seed_on_startup and allowed_hosts is None:
        allowed_hosts = ("127.0.0.1", "localhost")

    async def write_audit(entry: admin.AuditEntry) -> None:
        await VoucherAudit.acreate(
            action=entry.action,
            actor=entry.actor,
            target_type=entry.target_type,
            target_id=entry.target_id,
            summary=entry.summary,
            occurred_at=entry.occurred_at,
            metadata_json=json.dumps(dict(entry.metadata)),
        )

    site = admin.Admin(
        access=Access(auth=DemoAuth(), permissions=[]),
        secret=resolved_secret,
        site="Voucher Admin",
        per_page=5,
        audit=write_audit,
        stage_dir=stage_dir,
    )

    @site.admin(Voucher)
    class VoucherAdmin(ModelAdmin[Voucher]):
        slug = "vouchers"
        columns = ("code", "campaign", "discount_cents", "status", "note")
        search = ("code", "campaign")
        tabs = (
            admin.Tab("Active", {"status": "active"}),
            admin.Tab("Redeemed", {"status": "redeemed"}),
            admin.Tab("Revoked", {"status": "revoked"}),
        )

        def buttons(
            self, principal: Caller[Any], row: Voucher
        ) -> tuple[admin.ActionButton, ...]:
            _ = principal
            if row.status == "active":
                return (
                    admin.ActionButton(
                        "Revoke",
                        f"/admin/vouchers-ops/{row.id}/revoke",
                        tone=admin.Tone.DANGER,
                        return_to="/admin/vouchers",
                    ),
                )
            if row.status == "redeemed":
                return (
                    admin.ActionButton(
                        "Unredeem",
                        f"/admin/vouchers-ops/{row.id}/unredeem",
                        tone=admin.Tone.ACCENT,
                        return_to="/admin/vouchers",
                    ),
                )
            return ()

    _register_row_actions(site)
    _register_import_flow(site)

    async def _seed_startup(_ctx: object) -> None:
        await init_and_seed_vouchers_db(db_url)

    return Hinoki(
        include=[site],
        modules=[DatabaseModule(db_url)],
        settings=AppSettings(allowed_hosts=allowed_hosts) if allowed_hosts else None,
        on_startup=[_seed_startup] if seed_on_startup else (),
    )


async def init_and_seed_vouchers_db(db_url: str) -> None:
    """Create tables and seed 12 realistic vouchers spanning multiple pages."""
    opened = await Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE IF NOT EXISTS demo_vouchers ("
            "id TEXT PRIMARY KEY, "
            "code TEXT NOT NULL UNIQUE, "
            "campaign TEXT NOT NULL, "
            "discount_cents INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "note TEXT NOT NULL DEFAULT '')"
        )
        await opened.aexecute(
            "CREATE TABLE IF NOT EXISTS demo_voucher_audits ("
            "id TEXT PRIMARY KEY, "
            "action TEXT NOT NULL, "
            "actor TEXT NOT NULL, "
            "target_type TEXT NOT NULL, "
            "target_id TEXT NOT NULL, "
            "summary TEXT NOT NULL, "
            "occurred_at TEXT NOT NULL, "
            "metadata_json TEXT NOT NULL DEFAULT '{}')"
        )
        rows = await opened.afetch("SELECT COUNT(*) AS cnt FROM demo_vouchers")
        if rows[0]["cnt"] == 0:
            seeds = [
                ("VCH-ACT-001", "Spring Launch", 500, "active", "Partner batch A"),
                ("VCH-ACT-002", "Spring Launch", 500, "active", "Partner batch A"),
                ("VCH-ACT-003", "Spring Launch", 1000, "active", "Partner batch A"),
                ("VCH-ACT-004", "Spring Launch", 1000, "active", "Partner batch A"),
                ("VCH-ACT-005", "Spring Launch", 1500, "active", "Partner batch A"),
                ("VCH-ACT-006", "Spring Launch", 1500, "active", "Partner batch B"),
                ("VCH-ACT-007", "Spring Launch", 2000, "active", "Partner batch B"),
                ("VCH-ACT-008", "Spring Launch", 2500, "active", "VIP tier"),
                ("VCH-RED-001", "Winter Promo", 1000, "redeemed", "Used at checkout"),
                ("VCH-RED-002", "Winter Promo", 1000, "redeemed", "Used at checkout"),
                ("VCH-REV-001", "Winter Promo", 500, "revoked", "Cancelled order"),
                ("VCH-REV-002", "Winter Promo", 500, "revoked", "Duplicate issue"),
            ]
            for code, campaign, discount, status, note in seeds:
                await opened.aexecute(
                    "INSERT INTO demo_vouchers "
                    "(id, code, campaign, discount_cents, status, note) "
                    "VALUES ($1, $2, $3, $4, $5, $6)",
                    str(uuid4()),
                    code,
                    campaign,
                    discount,
                    status,
                    note,
                )
    finally:
        opened.close()


def main() -> None:
    from hinoki.serve import run_inline  # noqa: PLC0415 - CLI entrypoint only
    from hinoki.settings import ServerSettings  # noqa: PLC0415 - CLI entrypoint only

    tmp_dir = Path(tempfile.mkdtemp(prefix="hinoki-vouchers-demo-"))
    db_url = os.environ.get(
        "VOUCHERS_DB_URL", f"sqlite://{tmp_dir / 'vouchers.sqlite3'}"
    )
    app = build_voucher_import_app(db_url, seed_on_startup=True)
    port = int(os.environ.get("PORT", "8770"))
    run_inline(app, ("127.0.0.1", port), ServerSettings())


if __name__ == "__main__":
    main()
