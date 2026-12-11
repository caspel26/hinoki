"""``ActionButton(confirm=)`` asks before an action runs, and ``Redirect(tone=)``
colours the notice shown after it."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

from hinoki import Access, Hinoki, admin
from hinoki.admin import Tone
from hinoki.db import Database, DatabaseModule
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
