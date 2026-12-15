"""The admin's own accounts: passwords, sessions, expiry and grants."""

import base64
import hashlib
import hmac
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from hinoki.admin import users
from hinoki.admin.users import AdminAccounts, AdminSession, AdminUser, AdminUserError
from hinoki.crypto import HashingBusy, PasswordHasher
from hinoki.db import Database, DatabaseError
from hinoki.orm import migrator, use_database
from hinoki.settings import AdminSettings
from hinoki.utils import utc_now

PASSWORD = "correct horse battery"  # noqa: S105 - a fixture, not a credential
MIGRATIONS = Path(users.__file__).parent / "migrations"


class Clock:
    def __init__(self) -> None:
        self.now = utc_now()

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    connected = await Database.connect(f"sqlite://{tmp_path / 'admin.sqlite3'}")
    assert await migrator.apply(connected, MIGRATIONS, namespace="admin") == [
        "0001-initial",
        "0002-login-windows",
        "0003-rate-limits",
        "0004-mfa",
    ]
    with use_database(connected):
        yield connected
    connected.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def accounts(clock: Clock) -> AdminAccounts:
    weak = PasswordHasher(memory_kib=64, time_cost=1, allow_weak=True)
    return AdminAccounts(
        AdminSettings(session_hours=2, idle_minutes=30), hasher=weak, clock=clock
    )


async def test_a_user_is_stored_with_a_hashed_password(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("  Ada ", PASSWORD, superuser=True)

    assert (user.username, user.is_superuser, user.is_active) == ("ada", True, True)
    assert PASSWORD not in user.password_hash and user.password_hash.startswith(
        "$argon2id$"
    )


@pytest.mark.parametrize(
    ("username", "password", "message"),
    [
        ("", PASSWORD, "A username is"),
        ("white space", PASSWORD, "A username is"),
        ("ok", "short", "at least 12"),
        ("ok", "x" * 2000, "too long"),
    ],
)
async def test_bad_usernames_and_passwords_are_refused(
    database: Database,
    accounts: AdminAccounts,
    username: str,
    password: str,
    message: str,
) -> None:
    with pytest.raises(AdminUserError, match=message):
        await accounts.create_user(username, password)


async def test_a_username_is_unique_ignoring_case(
    database: Database, accounts: AdminAccounts
) -> None:
    await accounts.create_user("ada", PASSWORD)

    with pytest.raises(AdminUserError, match="already taken"):
        await accounts.create_user("ADA", PASSWORD)


async def test_verify_accepts_only_the_right_password_of_an_active_user(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)

    assert (await accounts.verify("ADA", PASSWORD)) is not None
    assert await accounts.verify("ada", "another password") is None
    assert await accounts.verify("nobody", PASSWORD) is None  # same work, same answer
    assert await accounts.verify("ada", "x" * 5000) is None
    user.is_active = False
    await user.asave()
    assert await accounts.verify("ada", PASSWORD) is None


async def test_a_session_resolves_until_it_expires(
    database: Database, accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    token = await accounts.open_session(user, "x" * 500)

    assert (await accounts.user_for(token)) is not None
    assert (await AdminSession.all().aget()).user_agent == "x" * 200
    assert (
        await AdminSession.all().aget()
    ).token_hash != token  # only a digest is kept
    clock.advance(minutes=20)
    assert await accounts.user_for(token) is not None  # used: the idle clock restarts
    clock.advance(minutes=29)
    assert await accounts.user_for(token) is not None
    clock.advance(minutes=29)
    assert await accounts.user_for(token) is not None
    clock.advance(minutes=40)  # past the two hours since sign-in
    assert await accounts.user_for(token) is None
    assert await AdminSession.all().acount() == 0  # an ended session is deleted


async def test_an_idle_session_ends(
    database: Database, accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    token = await accounts.open_session(user)

    clock.advance(minutes=31)

    assert await accounts.user_for(token) is None


async def test_unknown_inactive_and_oversized_tokens_resolve_to_nobody(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    token = await accounts.open_session(user)

    assert await accounts.user_for("") is None
    assert await accounts.user_for("nope") is None
    assert await accounts.user_for("t" * 5000) is None
    user.is_active = False
    await user.asave()
    assert await accounts.user_for(token) is None


async def test_closing_and_revoking_sessions(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    first = await accounts.open_session(user)
    second = await accounts.open_session(user)
    third = await accounts.open_session(user)

    await accounts.close_session(first)
    await accounts.revoke_sessions(user, keep=second)

    assert await accounts.user_for(first) is None
    assert await accounts.user_for(second) is not None
    assert await accounts.user_for(third) is None
    await accounts.revoke_sessions(user)
    assert await AdminSession.all().acount() == 0


async def test_changing_the_password_ends_every_session(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    token = await accounts.open_session(user)

    await accounts.set_password(user, "a different password")

    assert await accounts.user_for(token) is None
    assert await accounts.verify("ada", PASSWORD) is None
    assert await accounts.verify("ada", "a different password") is not None
    with pytest.raises(AdminUserError, match="at least 12"):
        await accounts.set_password(user, "short")


async def test_purge_removes_only_expired_sessions(
    database: Database, accounts: AdminAccounts, clock: Clock
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    await accounts.open_session(user)
    clock.advance(hours=1)
    await accounts.open_session(user)
    clock.advance(minutes=70)  # the first is past two hours, the second is not

    assert await accounts.purge_expired() == 1
    assert await AdminSession.all().acount() == 1


async def test_grants_are_replaced_as_a_set(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)

    await accounts.set_grants(user, {("posts", "view"), ("posts", "change")})
    await accounts.set_grants(user, {("posts", "view"), ("users", "add")})

    assert await accounts.grants(user.id) == {("posts", "view"), ("users", "add")}
    with pytest.raises(AdminUserError, match="Unknown permission"):
        await accounts.set_grants(user, {("posts", "explode")})
    assert await accounts.grants(user.id) == {("posts", "view"), ("users", "add")}


async def test_deleting_a_user_cascades_sessions_and_grants(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    await accounts.open_session(user)
    await accounts.set_grants(user, {("posts", "view")})
    await database.aexecute("PRAGMA foreign_keys = ON")

    await AdminUser.filter(id=user.id).adelete()

    assert await AdminSession.all().acount() == 0
    assert await accounts.grants(user.id) == frozenset()


def test_the_settings_bound_sessions_and_passwords() -> None:
    with pytest.raises(ValueError, match="session_hours"):
        AdminSettings(session_hours=0)
    with pytest.raises(ValueError, match="idle_minutes"):
        AdminSettings(session_hours=1, idle_minutes=61)
    with pytest.raises(ValueError, match="min_password_length"):
        AdminSettings(min_password_length=4)


async def test_a_session_opened_for_an_old_password_is_not_valid(
    database: Database, accounts: AdminAccounts
) -> None:
    """A sign-in that verified the old password while it was being reset."""
    user = await accounts.create_user("ada", PASSWORD)
    stale = await AdminUser.aget(id=user.id)  # what verify() returned before the reset

    await accounts.set_password(user, "a different password")
    token = await accounts.open_session(stale)

    assert await accounts.user_for(token) is None


async def test_deactivating_ends_the_sessions_and_reactivating_does_not_revive_them(
    database: Database, accounts: AdminAccounts
) -> None:
    user = await accounts.create_user("ada", PASSWORD)
    token = await accounts.open_session(user)

    await accounts.set_active(user, False)
    assert await accounts.user_for(token) is None
    await accounts.set_active(user, True)

    assert await accounts.user_for(token) is None
    assert await accounts.verify("ada", PASSWORD) is not None
    assert await accounts.user_for(await accounts.open_session(user)) is not None


async def test_custom_hasher_lazy_rehash_upgrades_on_verify(
    database: Database, clock: Clock
) -> None:
    class DualHasher:
        def hash(self, password: str) -> str:
            return f"v2${password[::-1]}"

        async def ahash(self, password: str) -> str:
            return self.hash(password)

        async def averify(self, password: str, stored: str) -> bool:
            if stored.startswith("v1$"):
                return stored == f"v1${password}"
            return stored == f"v2${password[::-1]}"

        def needs_rehash(self, stored: str) -> bool:
            return stored.startswith("v1$")

    svc = AdminAccounts(
        AdminSettings(session_hours=2, idle_minutes=30),
        hasher=cast(PasswordHasher, DualHasher()),
        clock=clock,
    )
    user = await AdminUser.acreate(
        username="legacy",
        password_hash=f"v1${PASSWORD}",
        is_active=True,
        is_superuser=True,
    )
    verified = await svc.verify("legacy", PASSWORD)
    assert verified is not None
    reloaded = await AdminUser.aget(id=user.id)
    assert reloaded.password_hash == f"v2${PASSWORD[::-1]}"


async def test_custom_hasher_uses_the_sync_async_pair_names(
    database: Database, clock: Clock
) -> None:
    class Reversing:
        def hash(self, password: str) -> str:
            return f"rev${password[::-1]}"

        async def ahash(self, password: str) -> str:
            return self.hash(password)

        async def averify(self, password: str, stored: str) -> bool:
            return stored == self.hash(password)

    svc = AdminAccounts(
        AdminSettings(session_hours=2, idle_minutes=30),
        hasher=cast(PasswordHasher, Reversing()),
        clock=clock,
    )
    user = await svc.create_user("grace", PASSWORD)

    assert user.password_hash == f"rev${PASSWORD[::-1]}"
    assert await svc.verify("grace", PASSWORD) is not None
    assert await svc.verify("grace", "wrong") is None
    for removed in ("hash_sync", "verify_sync"):
        assert not hasattr(PasswordHasher, removed)


# -- legacy PBKDF2 hashes: the worked example of docs/admin.md --------------------
# keep in sync with docs/admin.md#legacy-password-hashes

LEGACY = "pbkdf2_sha256$"
MIN_ITERATIONS = 10_000
# The highest count your old system ever wrote: it bounds the work a forged or
# corrupted row can cause at each sign-in.
MAX_ITERATIONS = 2_000_000


def parse_pbkdf2(stored: str) -> tuple[int, bytes, bytes] | None:
    """``(iterations, salt, digest)`` of ``pbkdf2_sha256$<iterations>$<salt>$<base64
    sha256>``, or ``None`` for anything malformed or out of bounds."""
    parts = stored.split("$")
    if len(parts) != 4:
        return None
    _, iterations, salt, expected = parts
    try:
        wanted = base64.b64decode(expected, validate=True)
    except ValueError:  # binascii.Error
        return None
    digits = iterations.isascii() and iterations.isdigit() and len(iterations) <= 9
    rounds = int(iterations) if digits else 0
    sound = MIN_ITERATIONS <= rounds <= MAX_ITERATIONS and bool(salt)
    if not sound or len(wanted) != hashlib.sha256().digest_size:
        return None
    return rounds, salt.encode(), wanted


def verify_pbkdf2(password: str, stored: str) -> bool:
    """A wrong password, never an error, for a malformed or out-of-bounds hash."""
    parsed = parse_pbkdf2(stored)
    if parsed is None:
        return False
    rounds, salt, wanted = parsed
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return hmac.compare_digest(actual, wanted)


class LegacyPasswordHasher(PasswordHasher):
    """Argon2id for every new hash; legacy PBKDF2 hashes still verify and are
    replaced by Argon2id at the user's next sign-in."""

    def verify(self, password: str, stored: str) -> bool:
        if stored.startswith(LEGACY):
            return verify_pbkdf2(password, stored)
        return super().verify(password, stored)

    def needs_rehash(self, stored: str) -> bool:
        return stored.startswith(LEGACY) or super().needs_rehash(stored)


def legacy(password: str, rounds: int = 10_000, salt: str = "pepper") -> str:
    """A hash as the old system wrote it, built independently of the code under test."""
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), rounds)
    return f"pbkdf2_sha256${rounds}${salt}${base64.b64encode(digest).decode()}"


@pytest.fixture
def legacy_accounts(clock: Clock) -> AdminAccounts:
    hasher = LegacyPasswordHasher(memory_kib=8, time_cost=1, allow_weak=True)
    return AdminAccounts(
        AdminSettings(session_hours=2, idle_minutes=30), hasher=hasher, clock=clock
    )


async def old_user(password: str, stored: str | None = None) -> AdminUser:
    return await AdminUser.acreate(
        username="legacy",
        password_hash=stored or legacy(password),
        is_active=True,
        created_at=utc_now(),
    )


async def test_legacy_pbkdf2_hash_verifies_and_is_upgraded_to_argon2id(
    database: Database, legacy_accounts: AdminAccounts
) -> None:
    user = await old_user(PASSWORD)

    assert await legacy_accounts.verify("legacy", PASSWORD) is not None

    stored = (await AdminUser.aget(id=user.id)).password_hash
    assert stored.startswith("$argon2id$")
    assert await legacy_accounts.verify("legacy", PASSWORD) is not None  # now Argon2id
    assert (await AdminUser.aget(id=user.id)).password_hash == stored


async def test_wrong_password_leaves_the_legacy_hash_unchanged(
    database: Database, legacy_accounts: AdminAccounts
) -> None:
    user = await old_user(PASSWORD)
    before = user.password_hash

    assert await legacy_accounts.verify("legacy", "wrong") is None

    assert (await AdminUser.aget(id=user.id)).password_hash == before


@pytest.mark.parametrize(
    "stored",
    [
        legacy(PASSWORD, rounds=MAX_ITERATIONS + 1),
        legacy(PASSWORD, rounds=1),
        "pbkdf2_sha256$x$s$h",
        "pbkdf2_sha256$10000$$" + base64.b64encode(b"x" * 32).decode(),
        "pbkdf2_sha256$10000$s$not base64!",
        "pbkdf2_sha256$10000$s$" + base64.b64encode(b"x" * 16).decode(),
        "pbkdf2_sha256$10000$s$a$b",
        "pbkdf2_sha256$\uff11\uff10\uff10\uff10\uff10$s$" + "A" * 44,
    ],
)
def test_out_of_bounds_and_malformed_legacy_hashes_are_wrong_passwords(
    stored: str,
) -> None:
    assert verify_pbkdf2(PASSWORD, stored) is False


async def test_a_short_legacy_password_still_signs_in_and_is_upgraded(
    database: Database, legacy_accounts: AdminAccounts
) -> None:
    short = "eight888"  # under the default min_password_length of 12
    user = await old_user(short)

    assert await legacy_accounts.verify("legacy", short) is not None

    assert (await AdminUser.aget(id=user.id)).password_hash.startswith("$argon2id$")


async def test_non_legacy_hashes_fall_through_to_argon2id(
    database: Database, legacy_accounts: AdminAccounts
) -> None:
    user = await legacy_accounts.create_user("fresh", PASSWORD)

    assert user.password_hash.startswith("$argon2id$")
    assert await legacy_accounts.verify("fresh", PASSWORD) is not None
    assert not legacy_accounts.hasher.needs_rehash(user.password_hash)


async def test_a_password_reset_during_the_sign_in_is_not_overwritten_by_the_upgrade(
    database: Database, legacy_accounts: AdminAccounts
) -> None:
    user = await old_user(PASSWORD)
    hasher = legacy_accounts.hasher
    new_hash = hasher.hash("a brand new password")

    class Racing(LegacyPasswordHasher):
        async def averify(self, password: str, stored: str) -> bool:
            genuine = await super().averify(password, stored)
            await AdminUser.aupdate(id=user.id, password_hash=new_hash)  # a reset
            return genuine

    legacy_accounts.hasher = Racing(memory_kib=8, time_cost=1, allow_weak=True)

    assert await legacy_accounts.verify("legacy", PASSWORD) is None

    assert (await AdminUser.aget(id=user.id)).password_hash == new_hash


@pytest.mark.parametrize("failure", [HashingBusy(), DatabaseError("down")])
async def test_a_failed_upgrade_does_not_fail_a_verified_sign_in(
    database: Database,
    legacy_accounts: AdminAccounts,
    failure: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = await old_user(PASSWORD)
    before = user.password_hash

    async def broken(password: str) -> str:
        raise failure

    legacy_accounts.hasher.ahash = broken  # type: ignore[method-assign]

    assert await legacy_accounts.verify("legacy", PASSWORD) is not None

    assert (await AdminUser.aget(id=user.id)).password_hash == before
    assert PASSWORD not in caplog.text
    assert await legacy_accounts.verify("legacy", PASSWORD) is not None  # no backoff
