"""The admin's second factor: TOTP, recovery codes, key ring, limits and sessions."""

import asyncio
import base64
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hinoki import core
from hinoki.admin.users import (
    AdminAccounts,
    AdminMfa,
    AdminPendingSession,
    AdminRecoveryCode,
    AdminSession,
    AdminUser,
    AdminUserError,
    migrations_path,
)
from hinoki.admin.users.mfa import STEP_SECONDS, MfaUnavailable
from hinoki.crypto import PasswordHasher
from hinoki.db import Database
from hinoki.errors import TooManyRequests
from hinoki.mfakeys import KeyRing, MfaKeyError
from hinoki.orm import migrator, use_database
from hinoki.settings import AdminSettings, Secret
from hinoki.utils import utc_now

PASSWORD = "correct horse battery"  # noqa: S105 - a fixture, not a credential
OLD = "old:" + base64.urlsafe_b64encode(b"o" * 32).decode()
NEW = "new:" + base64.urlsafe_b64encode(b"n" * 32).decode()


class Clock:
    def __init__(self) -> None:
        self.now = utc_now().replace(second=10, microsecond=0)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)

    @property
    def step(self) -> int:
        return int(self.now.timestamp()) // STEP_SECONDS


ADMIN_TABLES = (
    "hinoki_admin_users, hinoki_admin_sessions, hinoki_admin_grants, "
    "hinoki_admin_login_windows, hinoki_admin_rate_limits, hinoki_admin_mfa, "
    "hinoki_admin_recovery_codes, hinoki_admin_pending_sessions"
)


async def reset_postgres(database: Database) -> None:
    """Leave the disposable PostgreSQL database as it was found."""
    await database.aexecute(f"DROP TABLE IF EXISTS {ADMIN_TABLES} CASCADE")
    await database.aexecute("DELETE FROM hinoki_migrations WHERE name LIKE 'admin:%'")


@pytest.fixture(params=["sqlite", "postgres"])
async def database(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[Database]:
    if request.param == "postgres":
        url = os.environ.get("HINOKI_TEST_DATABASE_URL", "")
        if not url.startswith("postgres"):
            pytest.skip("HINOKI_TEST_DATABASE_URL is not a PostgreSQL database")
    else:
        url = f"sqlite://{tmp_path / 'mfa.sqlite3'}"
    connected = await Database.connect(url)
    if request.param == "postgres":
        await migrator.apply(connected, migrations_path(), namespace="admin")
        await reset_postgres(connected)
    await migrator.apply(connected, migrations_path(), namespace="admin")
    try:
        with use_database(connected):
            yield connected
    finally:
        if request.param == "postgres":
            await reset_postgres(connected)
        connected.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make(clock: Clock, *keys: str, **options: object) -> AdminAccounts:
    settings = AdminSettings(
        mfa_keys=tuple(Secret(key) for key in keys or (OLD,)),
        **options,  # type: ignore[arg-type]
    )
    weak = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    return AdminAccounts(settings, hasher=weak, clock=clock)


@pytest.fixture
def accounts(clock: Clock, database: Database) -> AdminAccounts:
    return make(clock)


async def enrolled(
    accounts: AdminAccounts, clock: Clock, name: str = "ada"
) -> tuple[AdminUser, bytes, list[str]]:
    user = await accounts.create_user(name, PASSWORD)
    mfa = accounts.mfa
    enrollment = await mfa.begin_enrollment(user, PASSWORD, "Hinoki")
    secret = base64.b32decode(enrollment.secret + "=" * (-len(enrollment.secret) % 8))
    done = await mfa.confirm(user, core.totp_code(secret, clock.step))
    return user, secret, done.codes


async def pending_for(accounts: AdminAccounts, user: AdminUser) -> AdminPendingSession:
    token = await accounts.open_pending(user, "mfa")
    found = await accounts.pending_for(token)
    assert found is not None
    return found[1]


async def test_enrollment_confirmation_activates_and_ends_other_sessions(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    mine = await accounts.open_session(user, "")
    other = await accounts.open_session(user, "")
    enrollment = await accounts.mfa.begin_enrollment(user, PASSWORD, "Hinoki")
    assert enrollment.uri.startswith("otpauth://totp/Hinoki%3Aada?secret=")
    assert "algorithm=SHA1&digits=6&period=30" in enrollment.uri
    assert not await accounts.mfa.enabled(user)
    secret = base64.b32decode(enrollment.secret + "=" * (-len(enrollment.secret) % 8))

    done = await accounts.mfa.confirm(
        user, core.totp_code(secret, clock.step), keep=mine
    )

    assert await accounts.mfa.enabled(user) and len(done.codes) == 10
    assert await accounts.user_for(mine) is not None
    assert await accounts.user_for(other) is None
    stored = await AdminMfa.all().aget()
    assert enrollment.secret not in stored.secret and stored.key_id == "old"
    hashes = [row.code_hash for row in await AdminRecoveryCode.all()]
    assert all(code.replace("-", "") not in hashes for code in done.codes)


async def test_enrollment_needs_the_password_and_expires(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    with pytest.raises(AdminUserError, match="password"):
        await accounts.mfa.begin_enrollment(user, "wrong password!!", "Hinoki")
    enrollment = await accounts.mfa.begin_enrollment(user, PASSWORD, "Hinoki")
    secret = base64.b32decode(enrollment.secret + "=" * (-len(enrollment.secret) % 8))
    clock.advance(minutes=11)

    with pytest.raises(AdminUserError, match="expired"):
        await accounts.mfa.confirm(user, core.totp_code(secret, clock.step))
    assert not await accounts.mfa.enabled(user)


async def test_a_setup_that_loses_the_race_to_a_confirmation_keeps_the_factor(
    accounts: AdminAccounts, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _, _ = await enrolled(accounts, clock)

    async def stale(_user: AdminUser) -> bool:
        return False

    monkeypatch.setattr(accounts.mfa, "enabled", stale)
    with pytest.raises(AdminUserError, match="already on"):
        await accounts.mfa.begin_enrollment(user, PASSWORD, "Hinoki")

    assert (await AdminMfa.all().aget()).status == "active"


async def test_a_wrong_confirmation_code_leaves_the_setup_pending(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    await accounts.mfa.begin_enrollment(user, PASSWORD, "Hinoki")

    with pytest.raises(AdminUserError):
        await accounts.mfa.confirm(user, "000000")

    assert (await AdminMfa.all().aget()).status == "pending"
    assert await AdminRecoveryCode.all().acount() == 0


async def test_totp_window_accepts_one_step_either_side_and_no_more(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, _ = await enrolled(accounts, clock)
    base = clock.step
    clock.advance(seconds=STEP_SECONDS * 5)
    for offset in (-2, 2):
        with pytest.raises(AdminUserError):
            await accounts.mfa.complete_totp(
                await pending_for(accounts, user),
                user,
                core.totp_code(secret, clock.step + offset),
            )
    assert base < clock.step
    for offset in (-1, 1):
        token = await accounts.mfa.complete_totp(
            await pending_for(accounts, user),
            user,
            core.totp_code(secret, clock.step + offset),
        )
        assert await accounts.user_for(token) is not None
        clock.advance(seconds=STEP_SECONDS * 3)


async def test_a_used_totp_step_is_refused_again(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, _ = await enrolled(accounts, clock)
    clock.advance(seconds=STEP_SECONDS * 3)
    code = core.totp_code(secret, clock.step)
    await accounts.mfa.complete_totp(await pending_for(accounts, user), user, code)

    with pytest.raises(AdminUserError, match="already used"):
        await accounts.mfa.complete_totp(await pending_for(accounts, user), user, code)
    older = core.totp_code(secret, clock.step - 1)
    with pytest.raises(AdminUserError):
        await accounts.mfa.complete_totp(await pending_for(accounts, user), user, older)


async def test_the_step_that_confirmed_enrollment_cannot_sign_in(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, _ = await enrolled(accounts, clock)

    with pytest.raises(AdminUserError):
        await accounts.mfa.complete_totp(
            await pending_for(accounts, user),
            user,
            core.totp_code(secret, clock.step),
        )


async def test_a_recovery_code_works_once(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, _, codes = await enrolled(accounts, clock)
    spaced = codes[0].upper()

    token = await accounts.mfa.complete_recovery(
        await pending_for(accounts, user), user, spaced
    )

    assert await accounts.user_for(token) is not None
    with pytest.raises(AdminUserError, match="already used"):
        await accounts.mfa.complete_recovery(
            await pending_for(accounts, user), user, codes[0]
        )
    assert await accounts.mfa.remaining(user) == 9


async def test_concurrent_use_of_one_recovery_code_succeeds_once(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, _, codes = await enrolled(accounts, clock)
    pendings = [await pending_for(accounts, user) for _ in range(4)]

    results = await asyncio.gather(
        *(accounts.mfa.complete_recovery(p, user, codes[3]) for p in pendings),
        return_exceptions=True,
    )

    assert sum(isinstance(r, str) for r in results) == 1
    assert sum(isinstance(r, AdminUserError) for r in results) == 3
    assert await accounts.mfa.remaining(user) == 9


async def test_a_pending_sign_in_is_promoted_once_with_a_new_token(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, _, codes = await enrolled(accounts, clock)
    token = await accounts.open_pending(user, "mfa")
    found = await accounts.pending_for(token)
    assert found is not None
    assert await accounts.user_for(token) is None  # no full access from a pending token

    full = await accounts.mfa.complete_recovery(found[1], user, codes[1])

    assert full != token and await accounts.user_for(full) is not None
    assert await accounts.pending_for(token) is None
    with pytest.raises(AdminUserError):
        await accounts.mfa.complete_recovery(found[1], user, codes[2])
    assert await accounts.mfa.remaining(user) == 9


async def test_a_pending_sign_in_expires(accounts: AdminAccounts, clock: Clock) -> None:
    user, _, _ = await enrolled(accounts, clock)
    token = await accounts.open_pending(user, "mfa")

    clock.advance(minutes=9)
    assert await accounts.pending_for(token) is not None
    clock.advance(minutes=2)
    assert await accounts.pending_for(token) is None
    assert await AdminPendingSession.all().acount() == 0


async def test_a_disabled_user_cannot_use_a_pending_sign_in(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, _, _ = await enrolled(accounts, clock)
    token = await accounts.open_pending(user, "mfa")
    await AdminUser.aupdate(id=user.id, is_active=False, returning=False)

    assert await accounts.pending_for(token) is None


async def test_revoking_needs_password_and_a_code_and_erases_everything(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, codes = await enrolled(accounts, clock)
    session = await accounts.open_session(user, "")
    clock.advance(seconds=STEP_SECONDS * 3)

    with pytest.raises(AdminUserError, match="password"):
        await accounts.mfa.disable(
            user, "wrong password!!", code=core.totp_code(secret, clock.step)
        )
    with pytest.raises(AdminUserError):
        await accounts.mfa.disable(user, PASSWORD, code="000000")
    assert await accounts.mfa.enabled(user)

    await accounts.mfa.disable(user, PASSWORD, recovery=codes[0])

    assert not await accounts.mfa.enabled(user)
    assert await AdminMfa.all().acount() == 0
    assert await AdminRecoveryCode.all().acount() == 0
    assert await accounts.user_for(session) is None
    assert await AdminSession.all().acount() == 0


async def test_revoking_with_a_totp_code(accounts: AdminAccounts, clock: Clock) -> None:
    user, secret, _ = await enrolled(accounts, clock)
    clock.advance(seconds=STEP_SECONDS * 3)

    await accounts.mfa.disable(user, PASSWORD, code=core.totp_code(secret, clock.step))

    assert not await accounts.mfa.enabled(user)


async def test_attempts_are_limited_per_scope_and_fail_closed(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, _, _ = await enrolled(accounts, clock)
    for _ in range(5):
        with pytest.raises(AdminUserError):
            await accounts.mfa.complete_totp(
                await pending_for(accounts, user), user, "000000"
            )
    with pytest.raises(TooManyRequests):
        await accounts.mfa.complete_totp(
            await pending_for(accounts, user), user, "000000"
        )
    # another scope has its own budget
    with pytest.raises(AdminUserError):
        await accounts.mfa.complete_recovery(
            await pending_for(accounts, user), user, "aaaa-aaaa-aaaa-aaaa"
        )


async def test_a_limiter_that_cannot_count_refuses_the_attempt(
    accounts: AdminAccounts, clock: Clock, database: Database
) -> None:
    user, secret, _ = await enrolled(accounts, clock)
    pending = await pending_for(accounts, user)
    clock.advance(seconds=STEP_SECONDS * 3)
    await database.aexecute("DROP TABLE hinoki_admin_rate_limits")

    with pytest.raises(MfaUnavailable):
        await accounts.mfa.complete_totp(
            pending, user, core.totp_code(secret, clock.step)
        )
    assert await accounts.pending_for(accounts.digest("x")) is None
    assert await AdminPendingSession.all().acount() == 1


async def test_rotation_keeps_old_secrets_readable_until_reencrypted(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, _ = await enrolled(accounts, clock)
    rotated = make(clock, NEW, OLD)
    clock.advance(seconds=STEP_SECONDS * 3)

    token = await rotated.mfa.complete_totp(
        await pending_for(rotated, user), user, core.totp_code(secret, clock.step)
    )
    assert await rotated.user_for(token) is not None
    assert await rotated.mfa.reencrypt() == (1, 1)
    assert (await AdminMfa.all().aget()).key_id == "new"
    assert await rotated.mfa.reencrypt() == (0, 1)

    only_new = make(clock, NEW)
    clock.advance(seconds=STEP_SECONDS * 3)
    again = await only_new.mfa.complete_totp(
        await pending_for(only_new, user), user, core.totp_code(secret, clock.step)
    )
    assert await only_new.user_for(again) is not None


async def test_a_missing_key_fails_closed_but_recovery_codes_still_work(
    accounts: AdminAccounts, clock: Clock
) -> None:
    user, secret, codes = await enrolled(accounts, clock)
    other = make(clock, NEW)
    clock.advance(seconds=STEP_SECONDS * 3)

    with pytest.raises(MfaKeyError, match="old"):
        await other.mfa.complete_totp(
            await pending_for(other, user), user, core.totp_code(secret, clock.step)
        )
    with pytest.raises(MfaKeyError, match="old"):
        await other.mfa.reencrypt()
    token = await other.mfa.complete_recovery(
        await pending_for(other, user), user, codes[5]
    )
    assert await other.user_for(token) is not None


async def test_without_a_key_ring_nothing_is_enrolled(
    clock: Clock, database: Database
) -> None:
    weak = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    bare = AdminAccounts(AdminSettings(), hasher=weak, clock=clock)
    user = await bare.create_user("ada", PASSWORD)

    with pytest.raises(MfaKeyError, match="mfa_keys"):
        await bare.mfa.begin_enrollment(user, PASSWORD, "Hinoki")


async def test_a_secret_does_not_decrypt_for_another_user(
    accounts: AdminAccounts, clock: Clock
) -> None:
    ada, _, _ = await enrolled(accounts, clock)
    grace, _, _ = await enrolled(accounts, clock, "grace")
    stolen = (await AdminMfa.aget(user_id=ada.id)).secret

    with pytest.raises(MfaKeyError):
        accounts.mfa.ring.open(stolen, accounts.mfa.context(grace.id))


def test_key_ring_validation_and_sealing() -> None:
    ring = KeyRing.parse((Secret(NEW), Secret(OLD)))

    sealed = ring.seal(b"secret", b"ctx")

    assert sealed.startswith("v1.new.") and ring.open(sealed, b"ctx") == b"secret"
    with pytest.raises(MfaKeyError):
        ring.open(sealed, b"other")
    with pytest.raises(MfaKeyError):
        ring.open(sealed[:-3] + "AAA", b"ctx")
    for bad in ("nokey", "k:short", "k!:" + NEW.split(":")[1]):
        with pytest.raises(ValueError, match="mfa_keys"):
            KeyRing.parse((Secret(bad),))
    with pytest.raises(ValueError, match="unique"):
        KeyRing.parse((Secret(OLD), Secret(OLD)))


def test_required_mfa_needs_a_key_ring() -> None:
    with pytest.raises(ValueError, match="mfa_keys"):
        AdminSettings(mfa_required=True).validate()
    AdminSettings(mfa_required=True, mfa_keys=Secret(OLD)).validate()
