"""Tests for form, upload, preview, and server confirmation in @site.action."""

from __future__ import annotations

import html as html_mod
import re
import shutil
import time
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest

from examples.admin_vouchers_import import (
    build_voucher_import_app,
    init_and_seed_vouchers_db,
)
from hinoki import Access, Hinoki, Schema, admin
from hinoki.admin.confirm import FAILED, resolve
from hinoki.admin.staging import ActionStageStore
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.db import Database, DatabaseModule
from hinoki.http import UploadedFile
from hinoki.orm import Model, pk
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET

BOUNDARY = "hinokipreviewboundary"
FORM_URLENCODED = {"content-type": "application/x-www-form-urlencoded"}


class HeaderAuth(BaseAuth[str]):
    async def authenticate(self, credentials: Credentials) -> Caller[str]:
        user = credentials.headers.get("x-user", "alice")
        perms = set(credentials.headers.get("x-perms", "*").split(","))
        return Caller(id=user, user=user, permissions=perms)


def multipart(fields: dict[str, str], files: list[tuple[str, str, bytes]]) -> bytes:
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        f"{value}\r\n".encode()
        for name, value in fields.items()
    ]
    parts += [
        f"--{BOUNDARY}\r\nContent-Disposition: form-data; "
        f'name="{name}"; filename="{filename}"\r\n'
        "Content-Type: text/csv\r\n\r\n".encode()
        + content
        + b"\r\n"
        for name, filename, content in files
    ]
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


def hidden_fields(html: str, action: str) -> dict[str, str]:
    form = html.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
    return {
        name: html_mod.unescape(value)
        for name, value in re.findall(
            r'type="hidden" name="([^"]+)" value="([^"]*)"', form
        )
    }


async def csrf_session(
    client: ASGIClient,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    req_headers = headers or {}
    clean_path, _, query = path.partition("?")
    shown = await client.get(clean_path, query=query, headers=req_headers)
    assert shown.status == 200, shown.raw
    match = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
    assert match is not None
    return match[1], {**req_headers, "cookie": f"hinoki_csrf={match[1]}"}


async def post_multipart(
    client: ASGIClient,
    path: str,
    fields: dict[str, str],
    files: list[tuple[str, str, bytes]],
    headers: dict[str, str],
) -> Any:
    return await client.post(
        path,
        body=multipart(fields, files),
        headers={
            **headers,
            "content-type": f"multipart/form-data; boundary={BOUNDARY}",
        },
    )


async def post_form(
    client: ASGIClient,
    path: str,
    pairs: list[tuple[str, str]],
    headers: dict[str, str],
) -> Any:
    return await client.post(
        path,
        body=urlencode(pairs).encode(),
        headers={**FORM_URLENCODED, **headers},
    )


def find_admin(app: Hinoki) -> admin.Admin:
    return cast(admin.Admin, app._admins[0])


@pytest.fixture
async def vouchers_db(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'vouchers_test.sqlite3'}"
    await init_and_seed_vouchers_db(url)
    return url


async def _fetch_counts(db_url: str) -> tuple[int, int]:
    conn = await Database.connect(db_url)
    try:
        v = await conn.afetch("SELECT COUNT(*) AS cnt FROM demo_vouchers")
        a = await conn.afetch("SELECT COUNT(*) AS cnt FROM demo_voucher_audits")
        return int(v[0]["cnt"]), int(a[0]["cnt"])
    finally:
        conn.close()


async def test_voucher_preview_only_leaves_domain_and_audit_untouched(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    csv_bytes = b"code,discount_cents,note\nVCH-NEW-01,750,VIP\nVCH-ACT-001,500,Dup\n"

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {
                "csrf": csrf,
                "_form": "Preview import",
                "campaign": "Autumn 2026",
                "note": "Batch 1",
                "return_to": "/admin/vouchers?status=active&page=2",
            },
            [("file", "vouchers.csv", csv_bytes)],
            hdrs,
        )

    assert preview.status == 200, preview.raw
    html = preview.raw.decode()
    assert "Preview import: Autumn 2026" in html
    assert "VCH-NEW-01" in html
    assert "Duplicate (skipped)" in html
    assert site.staging.pending_count == 1
    assert await _fetch_counts(vouchers_db) == (12, 0)
    site.staging.cleanup_all()


async def test_preview_savepoint_rolls_back_accidental_writes(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path / 'rollback.sqlite3'}"
    conn = await Database.connect(url)
    await conn.aexecute("CREATE TABLE items (id TEXT PRIMARY KEY, name TEXT NOT NULL)")
    conn.close()

    class Item(Model, table="items"):
        id: UUID = pk(default_factory=uuid4)
        name: str

    class NoteForm(Schema):
        name: str

    site = admin.Admin(access=Access(auth=HeaderAuth(), permissions=[]), secret=SECRET)

    @site.page("/items", title="Items")
    async def items_page(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(page.action_form(add_item, NoteForm, submit="Preview"))

    async def preview_with_write(
        context: admin.ConfirmContext[Any],
    ) -> admin.Confirmation:
        await Item.acreate(name=context.data.name)
        return admin.Confirmation("Preview", f"Add {context.data.name}?")

    @site.action("/items/add", form=NoteForm, confirm=preview_with_write)
    async def add_item(action: admin.ActionRequest[NoteForm]) -> admin.Redirect:
        assert action.data is not None
        await Item.acreate(name=action.data.name)
        return admin.Redirect(to=action.admin_url("items"))

    app = Hinoki(include=[site], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/items")
        preview = await post_form(
            client,
            "/admin/items/add",
            [("csrf", csrf), ("_form", "Preview"), ("name", "should-rollback")],
            hdrs,
        )
    assert preview.status == 200
    check = await Database.connect(url)
    try:
        rows = await check.afetch("SELECT * FROM items")
        assert rows == []
    finally:
        check.close()
    site.staging.cleanup_all()


async def test_cancel_discards_staged_upload_and_preserves_return_to(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    back = "/admin/vouchers?status=active&page=2"
    csv_bytes = b"code,discount_cents,note\nVCH-NEW-02,1200,Test\n"

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(
            client, f"/admin/vouchers-import?{urlencode({'return_to': back})}"
        )
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {
                "csrf": csrf,
                "_form": "Preview import",
                "campaign": "Cancel Test",
                "return_to": back,
            },
            [("file", "cancel.csv", csv_bytes)],
            hdrs,
        )
        assert preview.status == 200
        fields = hidden_fields(preview.raw.decode(), "/admin/vouchers-import/run")
        temp_dir = site.staging.temp_dir
        assert temp_dir is not None
        assert len(list(temp_dir.iterdir())) == 1

        cancelled = await post_form(
            client,
            "/admin/vouchers-import/run",
            [
                ("csrf", csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"]),
                ("return_to", fields["return_to"]),
                ("_cancel", "1"),
            ],
            hdrs,
        )

    assert cancelled.status == 303
    assert dict(cancelled.headers)["location"] == back
    assert site.staging.pending_count == 0
    assert list(temp_dir.iterdir()) == []
    assert await _fetch_counts(vouchers_db) == (12, 0)
    site.staging.cleanup_all()


async def test_partial_results_confirm_persists_valid_writes_audit_and_cleans_up(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    back = "/admin/vouchers?status=active&page=2"
    csv_bytes = (
        b"code,discount_cents,note\n"
        b"VCH-PART-01,800,First\n"
        b"VCH-PART-01,800,In-CSV duplicate\n"
        b"VCH-ACT-001,500,Existing DB duplicate\n"
        b"VCH-BAD-01,-5,Negative discount\n"
        b",500,Empty code\n"
        b"VCH-PART-02,1500,\n"
    )

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {
                "csrf": csrf,
                "_form": "Preview import",
                "campaign": "Partial Batch",
                "note": "Fallback note",
                "return_to": back,
            },
            [("file", "partial.csv", csv_bytes)],
            hdrs,
        )
        assert preview.status == 200
        fields = hidden_fields(preview.raw.decode(), "/admin/vouchers-import/run")
        temp_dir = site.staging.temp_dir
        assert temp_dir is not None and len(list(temp_dir.iterdir())) == 1

        done = await post_form(
            client,
            "/admin/vouchers-import/run",
            [
                ("csrf", csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"]),
                ("return_to", fields["return_to"]),
            ],
            hdrs,
        )

    assert done.status == 303
    loc = dict(done.headers)["location"]
    assert loc.startswith("/admin/vouchers?")
    assert "status=active" in loc
    assert "page=2" in loc
    assert "done=" in loc
    assert site.staging.pending_count == 0
    assert list(temp_dir.iterdir()) == []
    assert await _fetch_counts(vouchers_db) == (14, 1)

    conn = await Database.connect(vouchers_db)
    try:
        imported = await conn.afetch(
            "SELECT code, note FROM demo_vouchers "
            "WHERE campaign = 'Partial Batch' ORDER BY code"
        )
        assert [(r["code"], r["note"]) for r in imported] == [
            ("VCH-PART-01", "First"),
            ("VCH-PART-02", "Fallback note"),
        ]
        audits = await conn.afetch("SELECT action, summary FROM demo_voucher_audits")
        assert len(audits) == 1
        assert audits[0]["action"] == "vouchers.import"
        assert "Imported 2 vouchers" in audits[0]["summary"]
    finally:
        conn.close()
    site.staging.cleanup_all()


async def test_double_submit_returns_409_and_does_not_reapply(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    csv_bytes = b"code,discount_cents,note\nVCH-ONCE-01,900,Once\n"

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": csrf, "_form": "Preview import", "campaign": "Once"},
            [("file", "once.csv", csv_bytes)],
            hdrs,
        )
        fields = hidden_fields(preview.raw.decode(), "/admin/vouchers-import/run")
        payload = [
            ("csrf", csrf),
            ("_stage", fields["_stage"]),
            ("_confirmed", fields["_confirmed"]),
        ]

        first = await post_form(client, "/admin/vouchers-import/run", payload, hdrs)
        second = await post_form(client, "/admin/vouchers-import/run", payload, hdrs)

    assert first.status == 303
    assert second.status == 409
    assert "already been used" in second.raw.decode()
    assert await _fetch_counts(vouchers_db) == (13, 1)
    site.staging.cleanup_all()


async def test_expired_confirmation_returns_409_and_deletes_temp_files(
    vouchers_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    csv_bytes = b"code,discount_cents,note\nVCH-EXP-01,500,Exp\n"

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": csrf, "_form": "Preview import", "campaign": "Expired"},
            [("file", "exp.csv", csv_bytes)],
            hdrs,
        )
        assert preview.status == 200
        fields = hidden_fields(preview.raw.decode(), "/admin/vouchers-import/run")
        temp_dir = site.staging.temp_dir
        assert temp_dir is not None and len(list(temp_dir.iterdir())) == 1

        now += 601.0
        expired = await post_form(
            client,
            "/admin/vouchers-import/run",
            [
                ("csrf", csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"]),
            ],
            hdrs,
        )

    assert expired.status == 409
    assert "expired" in expired.raw.decode().lower()
    assert site.staging.pending_count == 0
    assert list(temp_dir.iterdir()) == []
    assert await _fetch_counts(vouchers_db) == (12, 0)
    site.staging.cleanup_all()


async def test_permissions_csrf_tampered_tokens_and_unsafe_return_to(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    csv_bytes = b"code,discount_cents,note\nVCH-SEC-01,500,Sec\n"

    async with ASGIClient(app) as client:
        # Unauthorized caller -> 404
        no_perm_hdrs = {"x-user": "bob", "x-perms": "vouchers:view"}
        bob_csrf, bob_hdrs = await csrf_session(
            client, "/admin/vouchers", headers=no_perm_hdrs
        )
        denied = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": bob_csrf, "_form": "Preview import", "campaign": "Bob"},
            [("file", "sec.csv", csv_bytes)],
            bob_hdrs,
        )
        assert denied.status == 404

        # Missing CSRF -> 403
        no_csrf = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": "0" * 64, "_form": "Preview import", "campaign": "Bad"},
            [("file", "sec.csv", csv_bytes)],
            {},
        )
        assert no_csrf.status == 403

        # Valid preview with unsafe return_to -> stripped, stage still works
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {
                "csrf": csrf,
                "_form": "Preview import",
                "campaign": "Safe",
                "return_to": "https://evil.example/phish",
            },
            [("file", "sec.csv", csv_bytes)],
            hdrs,
        )
        html = preview.raw.decode()
        assert preview.status == 200
        assert "evil.example" not in html
        fields = hidden_fields(html, "/admin/vouchers-import/run")
        assert "return_to" not in fields

        # Tampered _confirmed, missing _stage, wrong stage -> 403, keeps stage intact
        for bad_pairs in (
            [
                ("csrf", csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"][:-1] + "X"),
            ],
            [("csrf", csrf), ("_confirmed", fields["_confirmed"])],
            [
                ("csrf", csrf),
                ("_stage", "other-stage"),
                ("_confirmed", fields["_confirmed"]),
            ],
        ):
            bad = await post_form(client, "/admin/vouchers-import/run", bad_pairs, hdrs)
            assert bad.status == 403
        assert site.staging.pending_count == 1

        # Other user with full perms cannot consume alice's staged action -> 403
        eve_csrf, eve_hdrs = await csrf_session(
            client, "/admin/vouchers-import", headers={"x-user": "eve", "x-perms": "*"}
        )
        eve_try = await post_form(
            client,
            "/admin/vouchers-import/run",
            [
                ("csrf", eve_csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"]),
            ],
            eve_hdrs,
        )
        assert eve_try.status == 403
        assert site.staging.pending_count == 1
        assert await _fetch_counts(vouchers_db) == (12, 0)
    site.staging.cleanup_all()


async def test_zero_valid_rows_and_preview_form_error(vouchers_db: str) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)

    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import")
        # Only invalid/duplicate rows -> can_confirm=False, nothing staged
        no_valid = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": csrf, "_form": "Preview import", "campaign": "Empty"},
            [("file", "empty.csv", b"code,discount_cents,note\nVCH-ACT-001,500,dup\n")],
            hdrs,
        )
        assert no_valid.status == 200
        no_valid_html = no_valid.raw.decode()
        assert "No valid vouchers found to import." in no_valid_html
        assert "_confirmed" not in no_valid_html
        assert site.staging.pending_count == 0

        # Non-UTF-8 CSV -> FormError -> 422 re-rendered form, nothing staged
        bad_csv = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": csrf, "_form": "Preview import", "campaign": "BadBytes"},
            [("file", "bad.csv", b"\xff\xfe\x00\x00")],
            hdrs,
        )
        assert bad_csv.status == 422
        bad_html = bad_csv.raw.decode()
        assert "valid UTF-8" in bad_html
        assert "BadBytes" in bad_html
        assert "Choose the file again." in bad_html
        assert site.staging.pending_count == 0
    site.staging.cleanup_all()


def test_confirmation_rejects_interactive_blocks() -> None:
    btn = admin.ActionButton("Click", "/admin/x")
    with pytest.raises(TypeError, match="interactive"):
        admin.Confirmation("Title", "Body", blocks=(btn,))
    with pytest.raises(TypeError, match="interactive"):
        admin.Confirmation("Title", "Body", blocks=(admin.Section("Wrap", btn),))
    with pytest.raises(TypeError, match="interactive"):
        admin.Confirmation("Title", "Body", blocks=(admin.Table(("A",), [[btn]]),))
    with pytest.raises(TypeError, match="interactive"):
        admin.Confirmation("Title", "Body", blocks=(admin.Details({"Act": btn}),))
    with pytest.raises(ValueError, match=r"Confirmation\.submit"):
        admin.Confirmation("Title", "Body", submit="   ")
    with pytest.raises(ValueError, match=r"Confirmation\.submit"):
        admin.Confirmation("Title", "Body", submit=None)  # type: ignore[arg-type]


async def test_resolve_form_error_opt_in() -> None:
    ctx = admin.ConfirmContext[Any](
        principal=Caller(id="u1", user="u1", permissions=set()),
        action="/test",
    )

    def raise_form_error(_ctx: admin.ConfirmContext[Any]) -> admin.Confirmation:
        raise admin.FormError({"file": "bad"})

    assert await resolve(raise_form_error, ctx) == (409, FAILED)
    with pytest.raises(admin.FormError):
        await resolve(raise_form_error, ctx, allow_form_error=True)


def test_stage_store_recreates_deleted_temp_dir(tmp_path: Path) -> None:
    _ = tmp_path
    store = ActionStageStore(max_entries=4, max_total_bytes=1024)
    try:
        f1 = UploadedFile("file", "a.csv", "text/csv", b"11111")
        store.stage("u1", "k", "/a", None, {"file": f1}, now=100.0)
        assert store.temp_dir is not None and store.temp_dir.exists()
        shutil.rmtree(store.temp_dir)
        f2 = UploadedFile("file", "b.csv", "text/csv", b"22222")
        s2 = store.stage("u1", "k", "/a", None, {"file": f2}, now=101.0)
        p2 = s2.files["file"]
        assert p2 is not None and p2.path.exists()
    finally:
        store.cleanup_all()


def test_stage_store_evicts_oldest_when_bounded(tmp_path: Path) -> None:
    _ = tmp_path
    store = ActionStageStore(max_entries=2, max_total_bytes=1024)
    try:
        f1 = UploadedFile("file", "a.csv", "text/csv", b"11111")
        f2 = UploadedFile("file", "b.csv", "text/csv", b"22222")
        f3 = UploadedFile("file", "c.csv", "text/csv", b"33333")
        s1 = store.stage("u1", "k", "/a", None, {"file": f1}, now=100.0)
        p1 = s1.files["file"]
        assert p1 is not None and p1.path.exists()
        store.stage("u1", "k", "/a", None, {"file": f2}, now=101.0)
        store.stage("u1", "k", "/a", None, {"file": f3}, now=102.0)
        assert store.pending_count == 2
        assert not p1.path.exists()
    finally:
        store.cleanup_all()


async def test_permission_revoked_between_preview_and_confirm_is_404(
    vouchers_db: str,
) -> None:
    app = build_voucher_import_app(vouchers_db, secret=SECRET)
    site = find_admin(app)
    csv_bytes = b"code,discount_cents,note\nVCH-REVOKED-PERM,500,Test\n"

    async with ASGIClient(app) as client:
        full_hdrs = {"x-user": "alice", "x-perms": "vouchers:view,vouchers:add"}
        csrf, hdrs = await csrf_session(client, "/admin/vouchers-import", full_hdrs)
        preview = await post_multipart(
            client,
            "/admin/vouchers-import/run",
            {"csrf": csrf, "_form": "Preview import", "campaign": "PermDrop"},
            [("file", "perm.csv", csv_bytes)],
            hdrs,
        )
        assert preview.status == 200
        fields = hidden_fields(preview.raw.decode(), "/admin/vouchers-import/run")

        revoked_hdrs = {
            "x-user": "alice",
            "x-perms": "vouchers:view",
            "cookie": f"hinoki_csrf={csrf}",
        }
        confirm = await post_form(
            client,
            "/admin/vouchers-import/run",
            [
                ("csrf", csrf),
                ("_stage", fields["_stage"]),
                ("_confirmed", fields["_confirmed"]),
            ],
            revoked_hdrs,
        )
    assert confirm.status == 404
    assert await _fetch_counts(vouchers_db) == (12, 0)
    site.staging.cleanup_all()


async def test_form_only_and_file_only_confirmed_actions_and_refusal_cleanup(
    tmp_path: Path,
) -> None:
    url = f"sqlite://{tmp_path / 'variants.sqlite3'}"
    conn = await Database.connect(url)
    await conn.aexecute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
    conn.close()

    class Note(Model, table="notes"):
        id: UUID = pk(default_factory=uuid4)
        body: str

    class NoteForm(Schema):
        body: str

    site = admin.Admin(access=Access(auth=HeaderAuth(), permissions=[]), secret=SECRET)

    @site.page("/notes", title="Notes")
    async def notes_page(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.action_form(save_note, NoteForm, submit="Preview note"),
            page.action_form(upload_only, submit="Preview file"),
        )

    @site.action(
        "/notes/save",
        form=NoteForm,
        confirm=lambda ctx: admin.Confirmation("Save note", f"Save {ctx.data.body!r}?"),
    )
    async def save_note(action: admin.ActionRequest[NoteForm]) -> admin.Redirect:
        assert action.data is not None
        await Note.acreate(body=action.data.body)
        return admin.Redirect(to=action.admin_url("notes"))

    @site.action(
        "/notes/upload",
        confirm=lambda ctx: admin.Confirmation(
            "Upload",
            f"Process {ctx.files['doc'].filename}?",  # type: ignore[union-attr]
        ),
    )
    async def upload_only(
        action: admin.ActionRequest[None],
        doc: Annotated[UploadedFile, admin.File(accept=(".txt",))],
    ) -> admin.Redirect:
        text = doc.content.decode("utf-8").strip()
        await Note.acreate(body=text)
        if text == "refuse":
            raise admin.Refusal("Refused after write.")
        return admin.Redirect(to=action.admin_url("notes"))

    app = Hinoki(include=[site], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        csrf, hdrs = await csrf_session(client, "/admin/notes")

        # 1) Form-only confirmed action
        p1 = await post_form(
            client,
            "/admin/notes/save",
            [("csrf", csrf), ("_form", "Preview note"), ("body", "hello")],
            hdrs,
        )
        assert p1.status == 200
        assert "Save &#x27;hello&#x27;?" in p1.raw.decode()
        f1 = hidden_fields(p1.raw.decode(), "/admin/notes/save")
        c1 = await post_form(
            client,
            "/admin/notes/save",
            [
                ("csrf", csrf),
                ("_stage", f1["_stage"]),
                ("_confirmed", f1["_confirmed"]),
            ],
            hdrs,
        )
        assert c1.status == 303

        # 2) File-only confirmed action + Refusal cleanup + DB rollback
        p2 = await post_multipart(
            client,
            "/admin/notes/upload",
            {"csrf": csrf, "_form": "Preview file"},
            [("doc", "note.txt", b"refuse")],
            hdrs,
        )
        assert p2.status == 200
        f2 = hidden_fields(p2.raw.decode(), "/admin/notes/upload")
        temp_dir = site.staging.temp_dir
        assert temp_dir is not None and len(list(temp_dir.iterdir())) == 1
        c2 = await post_form(
            client,
            "/admin/notes/upload",
            [
                ("csrf", csrf),
                ("_stage", f2["_stage"]),
                ("_confirmed", f2["_confirmed"]),
            ],
            hdrs,
        )
        assert c2.status == 409
        assert "Refused after write." in c2.raw.decode()
        assert site.staging.pending_count == 0
        assert list(temp_dir.iterdir()) == []

    check = await Database.connect(url)
    try:
        rows = await check.afetch("SELECT body FROM notes")
        assert [r["body"] for r in rows] == ["hello"]
    finally:
        check.close()
    site.staging.cleanup_all()
