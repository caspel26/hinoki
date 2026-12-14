"""``ActionButton(confirm=)`` asks before an action runs, and ``Redirect(tone=)``
colours the notice shown after it."""

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlencode

import pytest

from hinoki import Access, Hinoki, Schema, admin, db
from hinoki.admin import Tone
from hinoki.admin.modeladmin import BulkAction, ModelAdmin
from hinoki.auth import BaseAuth, Caller, Credentials
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.http import UploadedFile
from hinoki.orm import Model, pk
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

FORM = {"content-type": "application/x-www-form-urlencoded"}


def application(url: str, calls: list[int]) -> Hinoki:
    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.page("/vouchers", title="Vouchers")
    async def vouchers(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.button(
                "Revoke",
                revoke,
                key=7,
                tone=Tone.DANGER,
                confirm="Revoke <this> voucher?",
            ),
            page.button("Touch", revoke, key=8),
        )

    @site.action(
        "/vouchers/{key}/revoke",
        notices={"done": "Voucher revoked.", "stale": "It had already expired."},
    )
    async def revoke(action: admin.ActionRequest[None], key: int) -> admin.Redirect:
        calls.append(key)
        back = action.return_to(action.admin_url("vouchers"))
        if key == 8:
            return admin.Redirect(to=back, notice="stale", tone=Tone.WARN)
        return admin.Redirect(to=back, notice="done")

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.fixture
async def database(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'confirm.sqlite3'}"
    opened = await Database.connect(url)
    opened.close()
    return url


async def post(app: Hinoki, path: str, data: dict[str, str]) -> Any:
    async with ASGIClient(app) as client:
        shown = await client.get("/admin/vouchers")
        csrf = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
        assert csrf is not None
        return await client.post(
            path,
            body=urlencode({"csrf": csrf[1], **data}).encode(),
            headers={**FORM, "cookie": f"hinoki_csrf={csrf[1]}"},
        )


async def get(app: Hinoki, path: str, query: str = "") -> str:
    async with ASGIClient(app) as client:
        reply = await client.get(path, query=query)
    assert reply.status == 200, reply.raw
    return reply.raw.decode()


def fields(html: str, action: str) -> dict[str, str]:
    """The hidden inputs of the form that posts to ``action``."""
    form = html.split(f'action="{action}"', 1)[1].split("</form>", 1)[0]
    return dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', form))


REVOKE = "/admin/vouchers/7/revoke"
ASKED = {"_confirm": "Revoke <this> voucher?", "_label": "Revoke", "_tone": "danger"}


async def test_a_confirmed_button_asks_before_the_action_runs(database: str) -> None:
    calls: list[int] = []
    app = application(database, calls)
    shown = fields(await get(app, "/admin/vouchers"), REVOKE)
    assert shown["_confirm"] == "Revoke &lt;this&gt; voucher?"

    asked = await post(app, REVOKE, {**ASKED, "return_to": "/admin/vouchers"})

    html = asked.raw.decode()
    assert asked.status == 200, html
    assert calls == []
    assert "Revoke &lt;this&gt; voucher?" in html and "<this>" not in html
    assert 'class="hn-btn hn-danger"' in html
    confirmed = fields(html, REVOKE)
    assert "_confirm" not in confirmed
    assert confirmed["return_to"] == "/admin/vouchers"

    done = await post(app, REVOKE, {"return_to": "/admin/vouchers"})

    assert done.status == 303, done.raw
    assert calls == [7]


async def test_asking_needs_the_csrf_token(database: str) -> None:
    calls: list[int] = []
    async with ASGIClient(application(database, calls)) as client:
        reply = await client.post(REVOKE, body=urlencode(ASKED).encode(), headers=FORM)

    assert reply.status == 403
    assert calls == []


async def test_cancel_never_leaves_the_admin(database: str) -> None:
    asked = await post(
        application(database, []),
        REVOKE,
        {**ASKED, "return_to": "https://example.com/"},
    )

    assert "example.com" not in asked.raw.decode()


async def test_asking_about_a_bad_path_parameter_is_not_found(database: str) -> None:
    reply = await post(application(database, []), "/admin/vouchers/x/revoke", ASKED)

    assert reply.status == 404


@pytest.mark.parametrize(
    ("key", "tone", "text"),
    [(7, "ok", "Voucher revoked."), (8, "warn", "It had already expired.")],
)
async def test_the_notice_has_the_redirects_tone(
    database: str, key: int, tone: str, text: str
) -> None:
    app = application(database, [])
    done = await post(app, f"/admin/vouchers/{key}/revoke", {})
    path, _, query = dict(done.headers)["location"].partition("?")

    html = await get(app, path, query)

    assert re.search(rf'class="hn-notice hn-tone-{tone}"[^\n]*{text}', html)


@pytest.mark.parametrize("done", ["act:vouchers:stale:nope", "act:vouchers:no:warn"])
async def test_a_made_up_notice_shows_nothing(database: str, done: str) -> None:
    html = await get(application(database, []), "/admin/vouchers", f"done={done}")

    assert "hn-notice" not in html


# --- Server-enforced confirmation tests (WP4 / RR-04) ----------------------


@db.soft_delete()
class ConfirmItem(Model, table="confirm_items"):
    id: int = pk()
    name: str
    done: bool = False
    deleted_at: datetime | None = None


class HeaderAuth(BaseAuth[str]):
    async def authenticate(self, credentials: Credentials) -> Caller[str]:
        user = credentials.headers.get("x-user", "alice")
        perms = set(credentials.headers.get("x-perms", "*").split(","))
        return Caller(id=user, user=user, permissions=perms)


def cancel_href(html: str) -> str:
    match = re.search(r'<a class="hn-btn" href="([^"]+)">Cancel</a>', html)
    assert match is not None
    return match[1]


def confirmed_app(
    url: str,
    calls: list[tuple[str, int]],
    *,
    secret: str | tuple[str, ...] = SECRET,
) -> Hinoki:
    site = admin.Admin(
        access=Access(auth=HeaderAuth(), permissions=[]),
        secret=secret,
    )

    async def _mark_bulk_done(
        rows: tuple[ConfirmItem, ...], _principal: Caller[Any]
    ) -> None:
        for row in rows:
            row.done = True
            await row.asave()

    @site.admin(ConfirmItem)
    class ConfirmItemAdmin(ModelAdmin[ConfirmItem]):
        columns = ("name", "done")
        bulk_delete = True
        allow_hard_delete = True
        bulk_actions = (
            BulkAction(
                "mark-done",
                "Mark done",
                "Mark selected items as done?",
                _mark_bulk_done,
            ),
        )

    @site.page("/items", title="Items", permission="items:view")
    async def items_page(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.button("Purge", purge_item, key=1),
            page.button("Purge 2", purge_item, key=2),
        )

    @site.action(
        "/items/{key}/purge",
        permission="items:purge",
        confirm="Permanently purge <this> item?",
        notices={"done": "Purged."},
    )
    async def purge_item(action: admin.ActionRequest[None], key: int) -> admin.Redirect:
        calls.append(("purge", key))
        back = action.return_to(action.admin_url("items"))
        return admin.Redirect(to=back, notice="done")

    @site.action(
        "/items/{key}/archive",
        permission="items:purge",
        confirm="Archive item?",
        notices={"done": "Archived."},
    )
    async def archive_item(
        action: admin.ActionRequest[None], key: int
    ) -> admin.Redirect:
        calls.append(("archive", key))
        return admin.Redirect(to=action.admin_url("items"), notice="done")

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.fixture
async def items_db(tmp_path: Path) -> str:
    url = f"sqlite://{tmp_path / 'confirm_items.sqlite3'}"
    opened = await Database.connect(url)
    await opened.aexecute(
        "CREATE TABLE confirm_items ("
        "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "done INTEGER NOT NULL DEFAULT 0, deleted_at TEXT NULL)"
    )
    await opened.aexecute(
        "INSERT INTO confirm_items (id, name, done) VALUES "
        "(1, 'alpha', 0), (2, 'beta', 0), (3, 'gamma', 0)"
    )
    opened.close()
    return url


async def _csrf_session(
    client: ASGIClient,
    path: str = "/admin/items",
    headers: dict[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    req_headers = headers or {}
    shown = await client.get(path, headers=req_headers)
    assert shown.status == 200, shown.raw
    csrf = re.search(r'name="csrf" value="([^"]+)"', shown.raw.decode())
    assert csrf is not None
    return csrf[1], {**req_headers, "cookie": f"hinoki_csrf={csrf[1]}"}


async def _post_form(
    client: ASGIClient,
    path: str,
    pairs: list[tuple[str, str]],
    headers: dict[str, str],
    *,
    query: str = "",
) -> Any:
    return await client.post(
        path,
        body=urlencode(pairs).encode(),
        query=query,
        headers={**FORM, **headers},
    )


async def test_declared_confirm_always_asks_with_declared_text(
    items_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    app = confirmed_app(items_db, calls)
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client)
        # No _confirmed and no _confirm (button without confirm=), plus spoofed _confirm
        reply = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("_confirm", "Spoofed text!")],
            hdrs,
        )
        html = reply.raw.decode()
        assert reply.status == 200, html
        assert calls == []
        assert "Permanently purge &lt;this&gt; item?" in html
        assert "Spoofed text!" not in html
        hidden = fields(html, "/admin/items/1/purge")
        assert "_confirmed" in hidden and hidden["_confirmed"].startswith("v1.")

        # Also a button without confirm= on an action that declares confirm=
        plain = await _post_form(client, "/admin/items/2/purge", [("csrf", csrf)], hdrs)
        assert plain.status == 200
        assert calls == []
        assert "Permanently purge &lt;this&gt; item?" in plain.raw.decode()


async def test_declared_confirm_cancel_link_respects_safe_return_to(
    items_db: str,
) -> None:
    app = confirmed_app(items_db, [])
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client)
        safe = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("return_to", "/admin/items?page=2")],
            hdrs,
        )
        assert cancel_href(safe.raw.decode()) == "/admin/items?page=2"
        saved_fields = fields(safe.raw.decode(), "/admin/items/1/purge")
        assert saved_fields["return_to"] == "/admin/items?page=2"

        offsite = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("return_to", "https://evil.example/")],
            hdrs,
        )
        assert cancel_href(offsite.raw.decode()) == "/admin"
        assert "evil.example" not in offsite.raw.decode()


async def test_declared_confirm_with_rendered_token_runs_once(items_db: str) -> None:
    calls: list[tuple[str, int]] = []
    app = confirmed_app(items_db, calls)
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client)
        asked = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("return_to", "/admin/items")],
            hdrs,
        )
        assert asked.status == 200
        token = fields(asked.raw.decode(), "/admin/items/1/purge")["_confirmed"]

        done = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("_confirmed", token), ("return_to", "/admin/items")],
            hdrs,
        )
        assert done.status == 303
        assert (
            dict(done.headers)["location"]
            == "/admin/items?done=act%3Aitems%2F%7Bkey%7D%2Fpurge%3Adone"
        )
        assert calls == [("purge", 1)]


async def test_declared_confirm_checks_permission_and_csrf_first(
    items_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    app = confirmed_app(items_db, calls)
    async with ASGIClient(app) as client:
        # Bad CSRF -> 403 before confirm page
        bad_csrf = await _post_form(
            client, "/admin/items/1/purge", [("csrf", "0" * 65)], {}
        )
        assert bad_csrf.status == 403
        assert "Permanently purge" not in bad_csrf.raw.decode()

        # No grant -> 404 and question never shown
        no_perm_hdrs = {"x-user": "bob", "x-perms": "items:view"}
        csrf, hdrs = await _csrf_session(client, headers=no_perm_hdrs)
        denied = await _post_form(
            client, "/admin/items/1/purge", [("csrf", csrf)], hdrs
        )
        assert denied.status == 404
        assert "Permanently purge" not in denied.raw.decode()
        assert calls == []


async def test_tampered_confirm_token_is_403_and_does_not_mutate(
    items_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    app = confirmed_app(items_db, calls)
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client)
        asked = await _post_form(client, "/admin/items/1/purge", [("csrf", csrf)], hdrs)
        token = fields(asked.raw.decode(), "/admin/items/1/purge")["_confirmed"]
        flipped = token[:-1] + ("0" if token[-1] != "0" else "1")

        for path, tok in (
            ("/admin/items/1/purge", flipped),  # flipped MAC
            ("/admin/items/1/purge", "malformed"),  # malformed
            ("/admin/items/2/purge", token),  # other row
            ("/admin/items/1/archive", token),  # other action
        ):
            r = await _post_form(
                client, path, [("csrf", csrf), ("_confirmed", tok)], hdrs
            )
            assert r.status == 403, (path, r.status)
            assert "The confirmation is invalid" in r.raw.decode()

        # Other user
        bob_csrf, bob_hdrs = await _csrf_session(
            client, headers={"x-user": "bob", "x-perms": "*"}
        )
        r_bob = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", bob_csrf), ("_confirmed", token)],
            bob_hdrs,
        )
        assert r_bob.status == 403

        # After CSRF cookie change (new CSRF token / nonce)
        new_csrf, new_hdrs = await _csrf_session(client)
        assert new_csrf != csrf
        r_cookie = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", new_csrf), ("_confirmed", token)],
            new_hdrs,
        )
        assert r_cookie.status == 403
        assert calls == []


async def test_expired_confirm_token_reasks_with_warning_and_rotated_key_verifies(
    items_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, int]] = []
    now = 1_700_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)

    app = confirmed_app(items_db, calls)
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client)
        asked = await _post_form(client, "/admin/items/1/purge", [("csrf", csrf)], hdrs)
        token = fields(asked.raw.decode(), "/admin/items/1/purge")["_confirmed"]

        # Advance past 10-minute TTL
        now += 601.0
        reasked = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("_confirmed", token)],
            hdrs,
        )
        assert reasked.status == 200
        html = reasked.raw.decode()
        assert "The confirmation expired; confirm again." in html
        assert "Permanently purge &lt;this&gt; item?" in html
        assert calls == []

    # Key rotation: token issued with old key still verifies when old key is secondary
    old_secret = "old-" + SECRET
    new_secret = "new-" + SECRET
    app_old = confirmed_app(items_db, calls, secret=old_secret)
    app_rotated = confirmed_app(items_db, calls, secret=(new_secret, old_secret))
    async with ASGIClient(app_old) as client_old:
        csrf_old, hdrs_old = await _csrf_session(client_old)
        asked_old = await _post_form(
            client_old, "/admin/items/1/purge", [("csrf", csrf_old)], hdrs_old
        )
        old_token = fields(asked_old.raw.decode(), "/admin/items/1/purge")["_confirmed"]

    async with ASGIClient(app_rotated) as client_rot:
        done_rot = await _post_form(
            client_rot,
            "/admin/items/1/purge",
            [("csrf", csrf_old), ("_confirmed", old_token)],
            hdrs_old,
        )
        assert done_rot.status == 303
        assert calls == [("purge", 1)]


async def test_bulk_confirmation_token_and_lifecycle_variants(items_db: str) -> None:
    app = confirmed_app(items_db, [])
    db_conn = await Database.connect(items_db)
    try:
        async with ASGIClient(app) as client:
            csrf, hdrs = await _csrf_session(client, "/admin/confirm-items")

            # No token -> confirm page
            ask = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [("csrf", csrf), ("action", "mark-done"), ("ids", "1"), ("ids", "2")],
                hdrs,
            )
            assert ask.status == 200
            token = fields(ask.raw.decode(), "/admin/confirm-items/bulk")["_confirmed"]

            # IDs altered after confirming -> 403
            altered = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [
                    ("csrf", csrf),
                    ("action", "mark-done"),
                    ("_confirmed", token),
                    ("ids", "1"),
                    ("ids", "3"),
                ],
                hdrs,
            )
            assert altered.status == 403
            rows = await db_conn.afetch(
                "SELECT id, done FROM confirm_items ORDER BY id"
            )
            assert [(r["id"], r["done"]) for r in rows] == [(1, 0), (2, 0), (3, 0)]

            # Valid token runs
            done = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [
                    ("csrf", csrf),
                    ("action", "mark-done"),
                    ("_confirmed", token),
                    ("ids", "1"),
                    ("ids", "2"),
                ],
                hdrs,
            )
            assert done.status == 303
            rows = await db_conn.afetch(
                "SELECT id, done FROM confirm_items ORDER BY id"
            )
            assert [(r["id"], r["done"]) for r in rows] == [(1, 1), (2, 1), (3, 0)]

            # Bulk soft-delete (default delete action)
            ask_del = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [("csrf", csrf), ("action", "delete"), ("ids", "1")],
                hdrs,
            )
            assert ask_del.status == 200
            del_tok = fields(ask_del.raw.decode(), "/admin/confirm-items/bulk")[
                "_confirmed"
            ]
            done_del = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [
                    ("csrf", csrf),
                    ("action", "delete"),
                    ("_confirmed", del_tok),
                    ("ids", "1"),
                ],
                hdrs,
            )
            assert done_del.status == 303
            del_row = await db_conn.afetch_one(
                "SELECT deleted_at FROM confirm_items WHERE id = 1"
            )
            assert del_row is not None and del_row["deleted_at"] is not None

            # Bulk restore from deleted view
            ask_res = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [("csrf", csrf), ("action", "restore"), ("ids", "1")],
                hdrs,
                query="deleted=1",
            )
            assert ask_res.status == 200
            res_tok = fields(
                ask_res.raw.decode(), "/admin/confirm-items/bulk?deleted=1"
            )["_confirmed"]
            done_res = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [
                    ("csrf", csrf),
                    ("action", "restore"),
                    ("_confirmed", res_tok),
                    ("ids", "1"),
                ],
                hdrs,
                query="deleted=1",
            )
            assert done_res.status == 303
            res_row = await db_conn.afetch_one(
                "SELECT deleted_at FROM confirm_items WHERE id = 1"
            )
            assert res_row is not None and res_row["deleted_at"] is None

            # Soft-delete again, then hard-delete
            await db_conn.aexecute(
                "UPDATE confirm_items "
                "SET deleted_at = '2026-12-01T00:00:00Z' WHERE id = 1"
            )
            ask_hd = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [("csrf", csrf), ("action", "hard-delete"), ("ids", "1")],
                hdrs,
                query="deleted=1",
            )
            assert ask_hd.status == 200
            hd_tok = fields(ask_hd.raw.decode(), "/admin/confirm-items/bulk?deleted=1")[
                "_confirmed"
            ]
            done_hd = await _post_form(
                client,
                "/admin/confirm-items/bulk",
                [
                    ("csrf", csrf),
                    ("action", "hard-delete"),
                    ("_confirmed", hd_tok),
                    ("ids", "1"),
                ],
                hdrs,
                query="deleted=1",
            )
            assert done_hd.status == 303
            assert (
                await db_conn.afetch_one("SELECT id FROM confirm_items WHERE id = 1")
                is None
            )
    finally:
        db_conn.close()


async def test_delete_requires_signed_confirm_token(items_db: str) -> None:
    app = confirmed_app(items_db, [])
    db_conn = await Database.connect(items_db)
    try:
        async with ASGIClient(app) as client:
            csrf, hdrs = await _csrf_session(client, "/admin/confirm-items/1/delete")

            # Direct POST without _confirmed -> confirm page (200), row survives
            direct = await _post_form(
                client, "/admin/confirm-items/1/delete", [("csrf", csrf)], hdrs
            )
            assert direct.status == 200
            row1 = await db_conn.afetch_one(
                "SELECT deleted_at FROM confirm_items WHERE id = 1"
            )
            assert row1 is not None and row1["deleted_at"] is None

            # Token for key 1 cannot delete key 2 -> 403
            form1 = await client.get("/admin/confirm-items/1/delete", headers=hdrs)
            tok1 = fields(form1.raw.decode(), "/admin/confirm-items/1/delete")[
                "_confirmed"
            ]
            cross = await _post_form(
                client,
                "/admin/confirm-items/2/delete",
                [("csrf", csrf), ("_confirmed", tok1)],
                hdrs,
            )
            assert cross.status == 403
            row2 = await db_conn.afetch_one(
                "SELECT deleted_at FROM confirm_items WHERE id = 2"
            )
            assert row2 is not None and row2["deleted_at"] is None

            # Token from delete_form deletes row 1
            done = await _post_form(
                client,
                "/admin/confirm-items/1/delete",
                [("csrf", csrf), ("_confirmed", tok1)],
                hdrs,
            )
            assert done.status == 303
            gone1 = await db_conn.afetch_one(
                "SELECT deleted_at FROM confirm_items WHERE id = 1"
            )
            assert gone1 is not None and gone1["deleted_at"] is not None
    finally:
        db_conn.close()


def test_confirm_registration_allows_form_and_files_and_rejects_reserved_field() -> (
    None
):
    class NoteForm(Schema):
        note: str

    class ReservedForm(Schema):
        _confirmed: str

    class ReservedStageForm(Schema):
        _stage: str

    class ReservedCancelForm(Schema):
        _cancel: str

    site = admin.Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)

    @site.action("/a", form=NoteForm, confirm="Run?")
    async def with_form(
        action: admin.ActionRequest[NoteForm],
    ) -> admin.Redirect:
        return admin.Redirect(to=action.admin_url())

    @site.action("/b", confirm="Upload?")
    async def with_file(
        action: admin.ActionRequest[None],
        upload: Annotated[UploadedFile, admin.File()],
    ) -> admin.Redirect:
        _ = upload
        return admin.Redirect(to=action.admin_url())

    with pytest.raises(RegistrationError, match="_confirmed"):

        @site.action("/c", form=ReservedForm)
        async def with_reserved(
            action: admin.ActionRequest[None],
        ) -> admin.Redirect:
            return admin.Redirect(to=action.admin_url())

    with pytest.raises(RegistrationError, match="_stage"):

        @site.action("/c2", form=ReservedStageForm)
        async def with_reserved_stage(
            action: admin.ActionRequest[None],
        ) -> admin.Redirect:
            return admin.Redirect(to=action.admin_url())

    with pytest.raises(RegistrationError, match="_cancel"):

        @site.action("/c3", form=ReservedCancelForm)
        async def with_reserved_cancel(
            action: admin.ActionRequest[None],
        ) -> admin.Redirect:
            return admin.Redirect(to=action.admin_url())

    with pytest.raises(RegistrationError, match="confirm"):

        @site.action("/d", confirm="   ")
        async def with_blank_confirm(
            action: admin.ActionRequest[None],
        ) -> admin.Redirect:
            return admin.Redirect(to=action.admin_url())


# --- Confirmation text built from the confirmed rows -----------------------

HOSTILE = "<script>alert(1)</script>"


def names(context: admin.ConfirmContext[ConfirmItem]) -> str:
    return ", ".join(row.name for row in context.rows)


def dynamic_app(url: str, calls: list[tuple[str, int]]) -> Hinoki:
    site = admin.Admin(access=Access(auth=HeaderAuth(), permissions=[]), secret=SECRET)

    async def mark(rows: tuple[ConfirmItem, ...], _principal: Caller[Any]) -> None:
        calls.extend(("mark", row.id) for row in rows)

    def explode(_context: admin.ConfirmContext[ConfirmItem]) -> admin.Confirmation:
        raise RuntimeError("secret detail")

    def refuse(_context: admin.ConfirmContext[ConfirmItem]) -> admin.Confirmation:
        raise admin.Refusal("Pick fewer rows.")

    @site.admin(ConfirmItem)
    class HiddenGamma(ModelAdmin[ConfirmItem]):
        columns = ("name",)
        bulk_delete = True
        bulk_actions = (
            BulkAction(
                "mark-done",
                "Mark done",
                lambda context: admin.Confirmation(
                    f"Mark {context.count} items",
                    f"Mark {names(context)} ({', '.join(context.keys)})?",
                ),
                mark,
            ),
            BulkAction("explode", "Explode", explode, mark),
            BulkAction("refuse", "Refuse", refuse, mark),
            BulkAction("wrong", "Wrong", cast(Any, lambda _context: "text"), mark),
        )

        def queryset(self, principal: Caller[Any]) -> Any:
            return ConfirmItem.exclude(name="gamma")

        async def delete_confirmation(
            self, context: admin.ConfirmContext[ConfirmItem]
        ) -> admin.Confirmation:
            return admin.Confirmation("Remove", f"Remove {names(context)} for good?")

    async def purge_text(
        context: admin.ConfirmContext[ConfirmItem],
    ) -> admin.Confirmation:
        row = await context.row(ConfirmItem, context.params["key"])
        return admin.Confirmation(f"Purge {row.id}", f"Purge {row.name}?")

    @site.action("/items/{key}/purge", confirm=purge_text, notices={"done": "Ok."})
    async def purge(action: admin.ActionRequest[None], key: int) -> admin.Redirect:
        calls.append(("purge", key))
        return admin.Redirect(to=action.admin_url(), notice="done")

    return Hinoki(include=[site], modules=[DatabaseModule(url)])


@pytest.fixture
async def dynamic_db(items_db: str) -> str:
    opened = await Database.connect(items_db)
    await opened.aexecute(
        "INSERT INTO confirm_items (id, name, done) VALUES (4, ?, 0)", HOSTILE
    )
    opened.close()
    return items_db


BULK = "/admin/confirm-items/bulk"


async def ask_bulk(
    client: ASGIClient, action: str, ids: list[str]
) -> tuple[Any, list[tuple[str, str]], dict[str, str]]:
    csrf, hdrs = await _csrf_session(client, "/admin/confirm-items")
    pairs = [("csrf", csrf), ("action", action), *(("ids", item) for item in ids)]
    return await _post_form(client, BULK, pairs, hdrs), pairs, hdrs


async def test_a_bulk_confirmation_is_built_from_the_selected_rows(
    dynamic_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    async with ASGIClient(dynamic_app(dynamic_db, calls)) as client:
        asked, pairs, hdrs = await ask_bulk(client, "mark-done", ["1", "2", "4"])
        html = asked.raw.decode()
        assert asked.status == 200, html
        assert "<title>Mark 3 items" in html
        assert (
            "Mark alpha, beta, &lt;script&gt;alert(1)&lt;/script&gt; (1, 2, 4)?" in html
        )
        assert HOSTILE not in html
        token = fields(html, BULK)["_confirmed"]

        tampered = [*pairs[:2], ("_confirmed", token), ("ids", "1"), ("ids", "2")]
        refused = await _post_form(client, BULK, tampered, hdrs)
        assert refused.status == 403
        assert calls == []

        done = await _post_form(client, BULK, [*pairs, ("_confirmed", token)], hdrs)
        assert done.status == 303, done.raw
        assert calls == [("mark", 1), ("mark", 2), ("mark", 4)]


async def test_a_bulk_confirmation_never_sees_a_row_out_of_scope(
    dynamic_db: str,
) -> None:
    async with ASGIClient(dynamic_app(dynamic_db, [])) as client:
        hidden, _, _ = await ask_bulk(client, "mark-done", ["1", "3"])
        assert hidden.status == 404
        assert "gamma" not in hidden.raw.decode()

        deleting, _, _ = await ask_bulk(client, "delete", ["1", "3"])
        html = deleting.raw.decode()
        assert deleting.status == 200, html
        assert "Remove alpha for good?" in html
        assert "gamma" not in html


@pytest.mark.parametrize(
    ("action", "shown"),
    [
        ("explode", "This confirmation could not be prepared."),
        ("refuse", "Pick fewer rows."),
        ("wrong", "This confirmation could not be prepared."),
    ],
)
async def test_a_failing_confirmation_is_refused_without_details(
    dynamic_db: str, action: str, shown: str
) -> None:
    calls: list[tuple[str, int]] = []
    async with ASGIClient(dynamic_app(dynamic_db, calls)) as client:
        reply, _, _ = await ask_bulk(client, action, ["1"])
    html = reply.raw.decode()
    assert reply.status == 409
    assert shown in html
    assert "secret detail" not in html and "Traceback" not in html
    assert "_confirmed" not in html
    assert calls == []


async def test_a_delete_confirmation_is_built_from_the_row(dynamic_db: str) -> None:
    async with ASGIClient(dynamic_app(dynamic_db, [])) as client:
        shown = await client.get("/admin/confirm-items/4/delete")
        hidden = await client.get("/admin/confirm-items/3/delete")
    html = shown.raw.decode()
    assert shown.status == 200, html
    assert "<title>Remove" in html
    assert "Remove &lt;script&gt;alert(1)&lt;/script&gt; for good?" in html
    assert HOSTILE not in html
    assert "_confirmed" in fields(html, "/admin/confirm-items/4/delete")
    assert hidden.status == 404


async def test_an_action_confirmation_reads_its_row_in_scope(dynamic_db: str) -> None:
    calls: list[tuple[str, int]] = []
    async with ASGIClient(dynamic_app(dynamic_db, calls)) as client:
        csrf, hdrs = await _csrf_session(client, "/admin/confirm-items")
        asked = await _post_form(client, "/admin/items/4/purge", [("csrf", csrf)], hdrs)
        html = asked.raw.decode()
        assert asked.status == 200, html
        assert "<title>Purge 4" in html
        assert "Purge &lt;script&gt;alert(1)&lt;/script&gt;?" in html
        token = fields(html, "/admin/items/4/purge")["_confirmed"]

        other = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("_confirmed", token)],
            hdrs,
        )
        assert other.status == 403
        hidden = await _post_form(
            client, "/admin/items/3/purge", [("csrf", csrf)], hdrs
        )
        assert hidden.status == 404
        assert "gamma" not in hidden.raw.decode()
        assert calls == []

        done = await _post_form(
            client,
            "/admin/items/4/purge",
            [("csrf", csrf), ("_confirmed", token)],
            hdrs,
        )
        assert done.status == 303, done.raw
        assert calls == [("purge", 4)]


def test_a_confirmation_text_is_bounded() -> None:
    with pytest.raises(ValueError, match="body"):
        admin.Confirmation("Title", "x" * 2001)
    with pytest.raises(ValueError, match="title"):
        admin.Confirmation(" ", "Body")


async def test_bulk_return_to_preserves_safe_redirect_and_rejects_unsafe(
    dynamic_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    async with ASGIClient(dynamic_app(dynamic_db, calls)) as client:
        csrf, hdrs = await _csrf_session(client, "/admin/confirm-items")
        safe_dest = "/admin/confirm-items?q=alpha"
        asked = await _post_form(
            client,
            BULK,
            [
                ("csrf", csrf),
                ("action", "mark-done"),
                ("ids", "1"),
                ("ids", "2"),
                ("return_to", safe_dest),
            ],
            hdrs,
        )
        html = asked.raw.decode()
        assert asked.status == 200, html
        assert cancel_href(html) == safe_dest
        hidden = fields(html, BULK)
        assert hidden["return_to"] == safe_dest
        token = hidden["_confirmed"]

        done = await _post_form(
            client,
            BULK,
            [
                ("csrf", csrf),
                ("action", "mark-done"),
                ("ids", "1"),
                ("ids", "2"),
                ("_confirmed", token),
                ("return_to", safe_dest),
            ],
            hdrs,
        )
        assert done.status == 303, done.raw
        location = dict(done.headers)["location"]
        assert location.startswith("/admin/confirm-items?q=alpha&done=")
        assert calls == [("mark", 1), ("mark", 2)]

        # Unsafe return_to is ignored on both confirm page and redirect
        offsite = await _post_form(
            client,
            BULK,
            [
                ("csrf", csrf),
                ("action", "mark-done"),
                ("ids", "1"),
                ("return_to", "https://evil.example/steal"),
            ],
            hdrs,
        )
        offsite_html = offsite.raw.decode()
        assert offsite.status == 200
        assert "evil.example" not in offsite_html
        assert cancel_href(offsite_html) == "/admin/confirm-items"
        token2 = fields(offsite_html, BULK)["_confirmed"]
        done2 = await _post_form(
            client,
            BULK,
            [
                ("csrf", csrf),
                ("action", "mark-done"),
                ("ids", "1"),
                ("_confirmed", token2),
                ("return_to", "https://evil.example/steal"),
            ],
            hdrs,
        )
        assert done2.status == 303
        assert dict(done2.headers)["location"].startswith("/admin/confirm-items?done=")


async def test_action_dynamic_confirm_with_return_to_flow(dynamic_db: str) -> None:
    calls: list[tuple[str, int]] = []
    site = admin.Admin(access=Access(auth=HeaderAuth(), permissions=[]), secret=SECRET)
    site.register(ConfirmItem)

    @site.page("/dashboard", title="Dashboard")
    async def dashboard(page: admin.PageRequest[None]) -> admin.Page:
        return admin.Page(
            page.button(
                "Purge alpha",
                purge,
                key=1,
                tone=Tone.DANGER,
                return_to=page.admin_url("dashboard", tab="done"),
            )
        )

    async def confirm_purge(
        context: admin.ConfirmContext[ConfirmItem],
    ) -> admin.Confirmation:
        row = await context.row(ConfirmItem, context.params["key"])
        return admin.Confirmation(f"Purge {row.name}", f"Permanently purge {row.name}?")

    @site.action(
        "/items/{key}/purge",
        confirm=confirm_purge,
        notices={"purged": "Item purged."},
    )
    async def purge(action: admin.ActionRequest[None], key: int) -> admin.Redirect:
        calls.append(("purge", key))
        dest = action.return_to(action.admin_url("dashboard"))
        return admin.Redirect(to=dest, notice="purged")

    app = Hinoki(include=[site], modules=[DatabaseModule(dynamic_db)])
    async with ASGIClient(app) as client:
        csrf, hdrs = await _csrf_session(client, "/admin/dashboard")
        asked = await _post_form(
            client,
            "/admin/items/1/purge",
            [("csrf", csrf), ("return_to", "/admin/dashboard?tab=done")],
            hdrs,
        )
        html = asked.raw.decode()
        assert asked.status == 200, html
        assert "Permanently purge alpha?" in html
        assert cancel_href(html) == "/admin/dashboard?tab=done"
        hidden = fields(html, "/admin/items/1/purge")
        assert hidden["return_to"] == "/admin/dashboard?tab=done"

        done = await _post_form(
            client,
            "/admin/items/1/purge",
            [
                ("csrf", csrf),
                ("_confirmed", hidden["_confirmed"]),
                ("return_to", hidden["return_to"]),
            ],
            hdrs,
        )
        assert done.status == 303
        location = dict(done.headers)["location"]
        assert location.startswith("/admin/dashboard?tab=done&done=")
        assert calls == [("purge", 1)]


async def test_a_list_opened_with_return_to_sends_its_selection_back(
    dynamic_db: str,
) -> None:
    calls: list[tuple[str, int]] = []
    back = "/admin/confirm-items/2?tab=done"
    async with ASGIClient(dynamic_app(dynamic_db, calls)) as client:
        listed = await client.get(
            "/admin/confirm-items", query=urlencode({"return_to": back})
        )
        html = listed.raw.decode()
        assert listed.status == 200, html
        bulk_url = re.search(r'<form method="post" action="([^"]+)"', html)
        assert bulk_url is not None
        action = bulk_url[1].replace("&amp;", "&")
        assert "return_to=" in action
        hidden = fields(html, bulk_url[1])
        assert hidden["return_to"] == back
        assert f'<a class="hn-btn" href="{back.replace("&", "&amp;")}">Back</a>' in html

        cookie = {"cookie": f"hinoki_csrf={hidden['csrf']}"}
        pairs = [
            ("csrf", hidden["csrf"]),
            ("action", "mark-done"),
            ("ids", "1"),
            ("ids", "2"),
            ("return_to", hidden["return_to"]),
        ]
        asked = await _post_form(client, action.split("?")[0], pairs, cookie)
        asked_html = asked.raw.decode()
        assert asked.status == 200, asked_html
        assert cancel_href(asked_html) == back.replace("&", "&amp;")
        token = fields(asked_html, BULK)["_confirmed"]
        done = await _post_form(client, BULK, [*pairs, ("_confirmed", token)], cookie)
        assert done.status == 303, done.raw
        assert dict(done.headers)["location"].startswith(f"{back}&done=action%3A")
        assert calls == [("mark", 1), ("mark", 2)]

        unsafe = await client.get(
            "/admin/confirm-items",
            query=urlencode({"return_to": "https://evil.example/x"}),
        )
        assert unsafe.status == 200
        assert "evil.example" not in unsafe.raw.decode()
        assert ">Back</a>" not in unsafe.raw.decode()
