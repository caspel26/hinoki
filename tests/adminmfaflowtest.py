"""The admin's second factor over HTTP: pending sign-ins, setup, challenge, revoke."""

import base64
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlencode

import pytest

from hinoki import Hinoki, core
from hinoki.admin import Admin
from hinoki.admin.users import (
    AdminAccounts,
    AdminMfa,
    AdminPendingSession,
    AdminSession,
    migrations_path,
)
from hinoki.crypto import PasswordHasher
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, migrator, pk, use_database
from hinoki.settings import AdminSettings, AppSettings, Secret
from hinoki.testing import ASGIClient, Response
from hinoki.utils import utc_now

PASSWORD = "correct horse battery"  # noqa: S105 - a fixture, not a credential
FORM = {"content-type": "application/x-www-form-urlencoded"}
KEY = "k1:" + base64.urlsafe_b64encode(b"k" * 32).decode()
COOKIE = "hinoki_admin_session"
CHALLENGE = "/admin/mfa/challenge"


class MfaNote(Model, table="mfa_notes"):
    id: int = pk()
    title: str


def build(required: bool) -> AdminAccounts:
    settings = AdminSettings(
        secret=Secret("s" * 40), mfa_keys=Secret(KEY), mfa_required=required
    )
    weak = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    return AdminAccounts(settings, hasher=weak)


def cookie_of(reply: Response, name: str) -> str:
    match = re.match(rf"{name}=([^;]*)", reply.headers.get("set-cookie", ""))
    return match.group(1) if match else ""


def csrf_of(reply: Response) -> str:
    found = re.search(r'name="csrf" value="([^"]+)"', str(reply.body))
    return found.group(1) if found else ""


async def start(
    tmp_path: Path, required: bool
) -> AsyncIterator[tuple[ASGIClient, AdminAccounts]]:
    url = f"sqlite://{tmp_path / 'flow.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await migrator.apply(database, migrations_path(), namespace="admin")
    await database.aexecute(
        "CREATE TABLE mfa_notes (id integer PRIMARY KEY, title text NOT NULL)"
    )
    accounts = build(required)
    site = Admin(users=accounts)
    site.register(MfaNote)
    app = Hinoki(
        settings=AppSettings(admin=accounts.settings),
        include=[site],
        modules=[DatabaseModule(url, max_size=2)],
    )
    with use_database(database):
        async with ASGIClient(app) as client:
            yield client, accounts
    database.close()


@pytest.fixture
async def optional(tmp_path: Path) -> AsyncIterator[tuple[ASGIClient, AdminAccounts]]:
    async for item in start(tmp_path, required=False):
        yield item


@pytest.fixture
async def required(tmp_path: Path) -> AsyncIterator[tuple[ASGIClient, AdminAccounts]]:
    async for item in start(tmp_path, required=True):
        yield item


def jar(session: str, csrf: str = "") -> dict[str, str]:
    cookies = f"{COOKIE}={session}" + (f"; hinoki_csrf={csrf}" if csrf else "")
    return {**FORM, "cookie": cookies}


async def sign_in(client: ASGIClient, name: str = "ada") -> Response:
    page = await client.get("/admin/login")
    csrf = csrf_of(page)
    return await client.post(
        "/admin/login",
        body=urlencode({"username": name, "password": PASSWORD, "csrf": csrf}).encode(),
        headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
    )


async def post(
    client: ASGIClient, path: str, session: str, page_path: str, **values: str
) -> Response:
    """POST with the CSRF token a GET of ``page_path`` issued for this session."""
    page = await client.get(page_path, headers={"cookie": f"{COOKIE}={session}"})
    csrf = csrf_of(page)
    body = urlencode({**values, "csrf": csrf}).encode()
    return await client.post(path, body=body, headers=jar(session, csrf))


def secret_of(reply: Response) -> bytes:
    found = re.search(r"Key: <code>([A-Z2-7]+)</code>", str(reply.body))
    assert found
    text = found.group(1)
    return base64.b32decode(text + "=" * (-len(text) % 8))


def step() -> int:
    return int(utc_now().timestamp()) // 30


async def enroll(
    client: ASGIClient, session: str, page: str = "/admin/mfa"
) -> tuple[Response, bytes]:
    shown = await post(client, "/admin/mfa/enroll", session, page, password=PASSWORD)
    assert shown.status == 200
    return shown, secret_of(shown)


async def test_a_password_only_sign_in_reaches_nothing_but_the_challenge(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD, superuser=True)
    full = await accounts.open_session(user, "")
    _, secret = await enroll(client, full)
    code = core.totp_code(secret, step())
    await post(client, "/admin/mfa/confirm", full, "/admin/mfa", code=code)
    assert await accounts.mfa.enabled(user)

    reply = await sign_in(client)

    assert reply.headers["location"] == "/admin/mfa/challenge"
    assert "Max-Age=600" in reply.headers["set-cookie"]
    pending = cookie_of(reply, COOKIE)
    assert await AdminSession.filter(user_id=user.id).acount() == 1  # only `full`
    for path in ("/admin", "/admin/mfa-notes", "/admin/password", "/admin/search"):
        blocked = await client.get(path, headers={"cookie": f"{COOKIE}={pending}"})
        assert (blocked.status, blocked.headers["location"]) == (303, "/admin/login")
    away = await client.get("/admin/mfa", headers={"cookie": f"{COOKIE}={pending}"})
    assert away.headers["location"] == "/admin/mfa/challenge"
    enrol = await post(
        client, "/admin/mfa/enroll", pending, "/admin/mfa/challenge", password=PASSWORD
    )
    assert enrol.headers["location"] == "/admin/mfa/challenge"
    challenge = await client.get(
        "/admin/mfa/challenge", headers={"cookie": f"{COOKIE}={pending}"}
    )
    assert challenge.status == 200 and "Authenticator code" in str(challenge.body)


async def test_the_challenge_needs_csrf_bound_to_the_pending_sign_in(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD)
    full = await accounts.open_session(user, "")
    _, secret = await enroll(client, full)
    await post(
        client,
        "/admin/mfa/confirm",
        full,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )
    first = cookie_of(await sign_in(client), COOKIE)
    second = cookie_of(await sign_in(client), COOKIE)
    page = await client.get(
        "/admin/mfa/challenge", headers={"cookie": f"{COOKIE}={first}"}
    )
    csrf = csrf_of(page)
    code = core.totp_code(secret, step() + 1)

    forged = await client.post(
        "/admin/mfa/challenge",
        body=urlencode({"code": code, "csrf": csrf}).encode(),
        headers=jar(second, cookie_of(page, "hinoki_csrf")),
    )
    missing = await client.post(
        "/admin/mfa/challenge",
        body=urlencode({"code": code}).encode(),
        headers=jar(first),
    )

    assert forged.status == missing.status == 403
    assert await AdminPendingSession.all().acount() == 2


async def test_a_code_completes_the_sign_in_with_a_rotated_token(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD, superuser=True)
    full = await accounts.open_session(user, "")
    _, secret = await enroll(client, full)
    await post(
        client,
        "/admin/mfa/confirm",
        full,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )
    pending = cookie_of(await sign_in(client), COOKIE)

    wrong = await post(
        client, "/admin/mfa/challenge", pending, "/admin/mfa/challenge", code="000000"
    )
    assert wrong.status == 422 and "wrong or was already used" in str(wrong.body)
    right = await post(
        client,
        "/admin/mfa/challenge",
        pending,
        "/admin/mfa/challenge",
        code=core.totp_code(secret, step() + 1),
    )

    assert (right.status, right.headers["location"]) == (303, "/admin")
    session = cookie_of(right, COOKIE)
    assert session != pending
    home = await client.get("/admin", headers={"cookie": f"{COOKIE}={session}"})
    assert home.status == 200
    old = await client.get("/admin", headers={"cookie": f"{COOKIE}={pending}"})
    assert old.status == 303 and await AdminPendingSession.all().acount() == 0


async def test_a_recovery_code_signs_in_and_cannot_be_replayed(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD, superuser=True)
    full = await accounts.open_session(user, "")
    _, secret = await enroll(client, full)
    done = await post(
        client,
        "/admin/mfa/confirm",
        full,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )
    codes = re.findall(r"<code>([a-z0-9]{4}(?:-[a-z0-9]{4}){3})</code>", str(done.body))
    assert len(codes) == 10

    pending = cookie_of(await sign_in(client), COOKIE)
    ok = await post(client, "/admin/mfa/recover", pending, CHALLENGE, recovery=codes[0])
    assert ok.headers["location"] == "/admin"
    again = cookie_of(await sign_in(client), COOKIE)
    replay = await post(
        client, "/admin/mfa/recover", again, CHALLENGE, recovery=codes[0]
    )

    assert replay.status == 422 and "recovery code" in str(replay.body)


async def test_enrolment_confirmation_revokes_other_sessions_and_shows_codes_once(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD)
    mine = await accounts.open_session(user, "")
    other = await accounts.open_session(user, "")
    shown, secret = await enroll(client, mine)
    assert "otpauth://totp/" in str(shown.body)

    wrong = await post(client, "/admin/mfa/confirm", mine, "/admin/mfa", code="000000")
    assert wrong.status == 422 and "Key:" not in str(wrong.body)
    done = await post(
        client,
        "/admin/mfa/confirm",
        mine,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )

    assert done.status == 200 and "Recovery codes" in str(done.body)
    assert await accounts.user_for(mine) is not None
    assert await accounts.user_for(other) is None
    status = await client.get("/admin/mfa", headers={"cookie": f"{COOKIE}={mine}"})
    assert "Recovery codes" not in str(status.body) and "left" in str(status.body)


async def test_changing_the_factor_needs_a_recent_sign_in(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD)
    old = await accounts.open_session(user, "")
    await AdminSession.aupdate(
        id=(await AdminSession.all().aget()).id,
        created_at=utc_now().replace(year=2020),
        returning=False,
    )

    reply = await post(
        client, "/admin/mfa/enroll", old, "/admin/mfa", password=PASSWORD
    )

    assert reply.status == 422 and "Sign in again" in str(reply.body)
    assert await AdminMfa.all().acount() == 0


async def test_revoking_ends_every_session(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD)
    mine = await accounts.open_session(user, "")
    _, secret = await enroll(client, mine)
    await post(
        client,
        "/admin/mfa/confirm",
        mine,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )

    refused = await post(
        client,
        "/admin/mfa/disable",
        mine,
        "/admin/mfa",
        password="wrong password!!",  # noqa: S106
        code=core.totp_code(secret, step() + 1),
    )
    assert refused.status == 422
    ended = await post(
        client,
        "/admin/mfa/disable",
        mine,
        "/admin/mfa",
        password=PASSWORD,
        code=core.totp_code(secret, step() + 1),
    )

    assert ended.headers["location"] == "/admin/login"
    assert not await accounts.mfa.enabled(user)
    assert await AdminSession.all().acount() == 0


async def test_required_mfa_confines_a_password_only_sign_in_to_setup(
    required: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = required
    user = await accounts.create_user("ada", PASSWORD, superuser=True)

    reply = await sign_in(client)

    assert reply.headers["location"] == "/admin/mfa"
    pending = cookie_of(reply, COOKIE)
    blocked = await client.get("/admin", headers={"cookie": f"{COOKIE}={pending}"})
    assert blocked.headers["location"] == "/admin/login"
    _, secret = await enroll(client, pending)
    done = await post(
        client,
        "/admin/mfa/confirm",
        pending,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )
    assert "Recovery codes" in str(done.body)
    assert (
        await client.get("/admin", headers={"cookie": f"{COOKIE}={pending}"})
    ).status == 303  # the pending token no longer opens anything
    assert await AdminPendingSession.all().acount() == 0
    assert await AdminSession.filter(user_id=user.id).acount() == 1
    assert await accounts.mfa.enabled(user)


async def test_required_mfa_sends_an_older_full_session_to_setup(
    required: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = required
    user = await accounts.create_user("ada", PASSWORD, superuser=True)
    full = await accounts.open_session(user, "")

    reply = await client.get("/admin", headers={"cookie": f"{COOKIE}={full}"})

    assert (reply.status, reply.headers["location"]) == (303, "/admin/mfa")
    assert (
        await client.get("/admin/mfa", headers={"cookie": f"{COOKIE}={full}"})
    ).status == 200


async def test_required_mfa_gives_an_old_full_session_a_way_to_sign_in_again(
    required: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = required
    user = await accounts.create_user("ada", PASSWORD, superuser=True)
    old = await accounts.open_session(user, "")
    await AdminSession.aupdate(
        id=(await AdminSession.all().aget()).id,
        created_at=utc_now().replace(year=2020),
        returning=False,
    )

    form = await client.get("/admin/mfa", headers={"cookie": f"{COOKIE}={old}"})
    assert "/admin/mfa/logout" in str(form.body) and "Cancel" not in str(form.body)
    refused = await post(
        client, "/admin/mfa/enroll", old, "/admin/mfa", password=PASSWORD
    )
    assert refused.status == 422 and "Sign in again" in str(refused.body)
    assert "/admin/mfa/logout" in str(refused.body)

    out = await post(client, "/admin/mfa/logout", old, "/admin/mfa")
    assert out.headers["location"] == "/admin/login"
    pending = cookie_of(await sign_in(client), COOKIE)
    started = await post(
        client, "/admin/mfa/enroll", pending, "/admin/mfa", password=PASSWORD
    )
    assert started.status == 200 and "Key: <code>" in str(started.body)


async def test_signing_out_of_a_pending_sign_in_deletes_it(
    optional: tuple[ASGIClient, AdminAccounts],
) -> None:
    client, accounts = optional
    user = await accounts.create_user("ada", PASSWORD)
    mine = await accounts.open_session(user, "")
    _, secret = await enroll(client, mine)
    await post(
        client,
        "/admin/mfa/confirm",
        mine,
        "/admin/mfa",
        code=core.totp_code(secret, step()),
    )
    pending = cookie_of(await sign_in(client), COOKIE)

    out = await post(client, "/admin/mfa/logout", pending, "/admin/mfa/challenge")

    assert out.headers["location"] == "/admin/login"
    assert await AdminPendingSession.all().acount() == 0
