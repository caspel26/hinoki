"""The second factor of the admin's own users: TOTP and single-use recovery codes.

Everything that decides lives in the database, so any worker answers the same way:
the encrypted secret and the newest accepted time step (``hinoki_admin_mfa``), the
recovery codes (``hinoki_admin_recovery_codes``), the sessions that owe a second
factor (``hinoki_admin_pending_sessions``) and the attempt counters (the shared
``RateLimit`` in ``hinoki_admin_rate_limits``). Nothing is kept in the memory of a
process.

* A TOTP code is RFC 6238 (HMAC-SHA1, 6 digits, 30 seconds) accepted within one step
  either side of now. A step is accepted once: the newest accepted step moves forward
  by one conditional update, so a replay of the same or an older code fails on
  every worker.
* A recovery code is spent by one conditional update of its row; of two requests
  that use the same code, one wins.
* A limiter that cannot count refuses the attempt (``MfaUnavailable``).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote
from uuid import UUID

from hinoki import core
from hinoki.admin.users.limits import MAX_CLIENTS, TABLE
from hinoki.admin.users.models import (
    AdminMfa,
    AdminPendingSession,
    AdminRecoveryCode,
    AdminUser,
)
from hinoki.admin.users.service import AdminUserError
from hinoki.auth import Caller
from hinoki.db import Database, UniqueViolation
from hinoki.errors import TooManyRequests
from hinoki.mfakeys import KeyRing, MfaKeyError
from hinoki.orm.context import current_database
from hinoki.ratelimit import DatabaseLimits, RateLimit, RateLimitContext

if TYPE_CHECKING:
    from collections.abc import Callable

    from hinoki.admin.users.service import AdminAccounts

log = logging.getLogger("hinoki.admin")

STEP_SECONDS = 30
WINDOW = 1  # steps accepted either side of the current one
SECRET_BYTES = 20  # the 160 bits RFC 4226 recommends
RECOVERY_CODES = 10
RECOVERY_LENGTH = 16
RECOVERY_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/i/l
MAX_PENDING = 5  # sign-ins that may wait for a second factor at once, per user
ATTEMPTS = 5
ATTEMPT_WINDOW = 300  # seconds: a burst of ATTEMPTS, then one more each minute
SCOPES = ("challenge", "enroll", "confirm", "recover", "revoke")
WRONG_CODE = "That code is wrong or was already used."
WRONG_RECOVERY = "That recovery code is wrong or was already used."
NO_SETUP = "There is no setup to confirm, or it expired. Start again."
ALREADY_ON = "Two-factor authentication is already on."
WRONG_PASSWORD = "The password is wrong."  # noqa: S105 - a message, not a credential
SIGNED_OUT = "This sign-in has ended. Sign in again."


class MfaUnavailable(Exception):
    """The attempt limiter could not count, so the attempt is refused."""


@dataclass(frozen=True, slots=True)
class Enrollment:
    secret: str  # base32, shown once
    uri: str  # ``otpauth://`` provisioning URI, shown once


@dataclass(frozen=True, slots=True)
class Confirmed:
    codes: list[str]  # the recovery codes, shown once
    token: str | None  # the new session token when the sign-in was waiting


def lookup(kind: type[object]) -> object:
    if kind is Database:
        return current_database()
    raise LookupError(kind.__name__)


class MfaLimits:
    """One shared limiter per kind of attempt, counted per user (not per address, so
    a guesser who rotates addresses meets the same budget)."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        storage = DatabaseLimits(table=TABLE, max_rows=MAX_CLIENTS * 10)
        self.policies = {
            scope: RateLimit(
                ATTEMPTS,
                ATTEMPT_WINDOW,
                key="caller",
                scope=f"admin-mfa-{scope}",
                storage=storage,
                on_error="closed",
                clock=clock,
            )
            for scope in SCOPES
        }

    async def take(self, scope: str, user: AdminUser) -> None:
        """Count one attempt; ``TooManyRequests`` when the budget is spent."""
        caller = Caller(str(user.id), user)
        context = RateLimitContext("POST", f"/mfa/{scope}", None, caller, lookup)
        try:
            await self.policies[scope].acheck(context)
        except TooManyRequests:
            raise
        except Exception:
            log.error("admin: the second-factor attempt limiter failed", exc_info=True)
            raise MfaUnavailable(
                "Attempts cannot be counted right now, so none are accepted. "
                "Try again later."
            ) from None


def recovery_code() -> str:
    raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(RECOVERY_LENGTH))
    return "-".join(raw[i : i + 4] for i in range(0, RECOVERY_LENGTH, 4))


def normalized(code: str) -> str:
    return "".join(code.lower().split()).replace("-", "")


def provisioning_uri(issuer: str, account: str, secret: str) -> str:
    label = quote(f"{issuer}:{account}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer, safe='')}"
        f"&algorithm=SHA1&digits=6&period={STEP_SECONDS}"
    )


class AdminMfaService:
    """Enrolment, confirmation, challenge, recovery and revocation of one admin."""

    def __init__(self, accounts: AdminAccounts) -> None:
        self.accounts = accounts
        self.limits = MfaLimits(accounts.clock)
        self.cached: tuple[object, KeyRing] | None = None

    # -- small helpers -------------------------------------------------------

    def now(self) -> datetime:
        return self.accounts.clock()

    def current_step(self) -> int:
        return int(self.now().timestamp()) // STEP_SECONDS

    @property
    def ring(self) -> KeyRing:
        """The key ring of ``admin.mfa_keys``; without one nothing is encrypted and
        nothing is accepted."""
        keys = self.accounts.settings.mfa_keys
        if keys is None:
            raise MfaKeyError(
                "admin.mfa_keys is not set: the second factor needs a key ring to "
                "encrypt its secrets (see the admin guide)"
            )
        if self.cached is None or self.cached[0] is not keys:
            self.cached = (keys, KeyRing.parse(keys))
        return self.cached[1]

    @staticmethod
    def context(user_id: UUID) -> bytes:
        """What a sealed secret is bound to: it decrypts only for its own user."""
        return b"hinoki-admin-mfa-totp\x00" + user_id.bytes

    @staticmethod
    def digest(user: AdminUser, code: str) -> str:
        material = b"hinoki-admin-recovery\x00" + user.id.bytes + b"\x00"
        return hashlib.sha256(material + normalized(code).encode()).hexdigest()

    async def enabled(self, user: AdminUser) -> bool:
        return await AdminMfa.filter(user_id=user.id, status="active").acount() > 0

    async def remaining(self, user: AdminUser) -> int:
        return await AdminRecoveryCode.filter(
            user_id=user.id, used_at__isnull=True
        ).acount()

    async def check_password(self, user: AdminUser, password: str) -> None:
        if await self.accounts.verify(user.username, password) is None:
            raise AdminUserError(WRONG_PASSWORD)

    def matching_step(self, user: AdminUser, row: AdminMfa, code: str) -> int:
        """The time step of a valid ``code``; ``MfaKeyError`` when the secret cannot
        be decrypted (fails closed), ``AdminUserError`` for a wrong code."""
        secret = self.ring.open(row.secret, self.context(user.id))
        step = core.totp_match(secret, self.current_step(), WINDOW, code.strip())
        if step is None:
            raise AdminUserError(WRONG_CODE)
        return step

    @staticmethod
    async def claim_step(row: AdminMfa, step: int) -> None:
        """Accept ``step`` only if it is newer than every step accepted before."""
        changed = await AdminMfa.aupdate_where(
            {"id": row.id, "status": "active", "last_step__lt": step},
            {"last_step": step},
            returning=False,
        )
        if changed != 1:
            raise AdminUserError(WRONG_CODE)

    async def spend(self, user: AdminUser, code: str) -> None:
        """Use a recovery code: one conditional update, so it succeeds once."""
        changed = await AdminRecoveryCode.aupdate_where(
            {
                "user_id": user.id,
                "code_hash": self.digest(user, code),
                "used_at__isnull": True,
            },
            {"used_at": self.now()},
            returning=False,
        )
        if changed != 1:
            raise AdminUserError(WRONG_RECOVERY)

    async def erase(self, user: AdminUser) -> None:
        """Delete the secret, the recovery codes and every session of the user."""
        await AdminMfa.filter(user_id=user.id).adelete()
        await AdminRecoveryCode.filter(user_id=user.id).adelete()
        await self.accounts.revoke_sessions(user)

    # -- enrolment ------------------------------------------------------------

    async def begin_enrollment(
        self, user: AdminUser, password: str, issuer: str
    ) -> Enrollment:
        """Start setup after a password re-check: a new pending secret (any older
        pending one is replaced) valid for ``mfa_pending_minutes``."""
        ring = self.ring
        await self.limits.take("enroll", user)
        await self.check_password(user, password)
        secret = secrets.token_bytes(SECRET_BYTES)
        expires = self.now() + timedelta(
            minutes=self.accounts.settings.mfa_pending_minutes
        )
        try:
            async with current_database().atomic():
                if await self.enabled(user):
                    raise AdminUserError(ALREADY_ON)
                # Only a pending row is replaced: a confirmation that won the race
                # keeps its active factor, and the unique user_id refuses ours.
                await AdminMfa.filter(user_id=user.id, status="pending").adelete()
                await AdminMfa.acreate(
                    user_id=user.id,
                    secret=ring.seal(secret, self.context(user.id)),
                    key_id=ring.active,
                    status="pending",
                    expires_at=expires,
                    created_at=self.now(),
                )
        except UniqueViolation:
            raise AdminUserError(ALREADY_ON) from None
        text = base64.b32encode(secret).decode().rstrip("=")
        return Enrollment(text, provisioning_uri(issuer, user.username, text))

    async def confirm(
        self,
        user: AdminUser,
        code: str,
        *,
        keep: str | None = None,
        pending: AdminPendingSession | None = None,
        user_agent: str = "",
    ) -> Confirmed:
        """Activate the pending secret when ``code`` is valid, in one transaction:
        new recovery codes, every other session ended, and (for a sign-in that was
        waiting to enrol) the pending session replaced by a full one."""
        await self.limits.take("confirm", user)
        now = self.now()
        row = await AdminMfa.aget_or_none(user_id=user.id, status="pending")
        if row is None or row.expires_at is None or row.expires_at <= now:
            raise AdminUserError(NO_SETUP)
        step = self.matching_step(user, row, code)
        codes = [recovery_code() for _ in range(RECOVERY_CODES)]
        async with current_database().atomic():
            await self.activate(row, step, now)
            await AdminRecoveryCode.filter(user_id=user.id).adelete()
            for each in codes:
                await AdminRecoveryCode.acreate(
                    user_id=user.id, code_hash=self.digest(user, each)
                )
            await self.accounts.revoke_sessions(
                user, keep=keep, keep_pending=pending.id if pending else None
            )
            token = await self.promote(pending, user, user_agent) if pending else None
        return Confirmed(codes, token)

    @staticmethod
    async def activate(row: AdminMfa, step: int, now: datetime) -> None:
        changed = await AdminMfa.aupdate_where(
            {
                "id": row.id,
                "status": "pending",
                "secret": row.secret,
                "expires_at__gt": now,
            },
            {
                "status": "active",
                "last_step": step,
                "expires_at": None,
                "confirmed_at": now,
            },
            returning=False,
        )
        if changed != 1:
            raise AdminUserError(NO_SETUP)

    # -- sign-in --------------------------------------------------------------

    async def after_password(self, user: AdminUser) -> str:
        """What a correct password earns: ``full``, ``mfa`` (a code is owed) or
        ``enroll`` (a second factor is required but not set up)."""
        if await self.enabled(user):
            return "mfa"
        return "enroll" if self.accounts.settings.mfa_required else "full"

    async def promote(
        self, pending: AdminPendingSession, user: AdminUser, user_agent: str
    ) -> str:
        """Swap a pending session for a full one with a new token. The pending row
        is deleted by a conditional delete, so it can be promoted only once."""
        if await AdminPendingSession.filter(id=pending.id).adelete() != 1:
            raise AdminUserError(SIGNED_OUT)
        return await self.accounts.open_session(user, user_agent)

    async def complete_totp(
        self,
        pending: AdminPendingSession,
        user: AdminUser,
        code: str,
        user_agent: str = "",
    ) -> str:
        """Finish a sign-in with a TOTP code; the new full session's token."""
        await self.limits.take("challenge", user)
        row = await AdminMfa.aget_or_none(user_id=user.id, status="active")
        if row is None:
            raise AdminUserError(SIGNED_OUT)
        step = self.matching_step(user, row, code)
        async with current_database().atomic():
            await self.claim_step(row, step)
            return await self.promote(pending, user, user_agent)

    async def complete_recovery(
        self,
        pending: AdminPendingSession,
        user: AdminUser,
        code: str,
        user_agent: str = "",
    ) -> str:
        """Finish a sign-in with a recovery code, which is spent."""
        await self.limits.take("recover", user)
        async with current_database().atomic():
            await self.spend(user, code)
            return await self.promote(pending, user, user_agent)

    # -- revocation -------------------------------------------------------------

    async def disable(
        self,
        user: AdminUser,
        password: str,
        *,
        code: str = "",
        recovery: str = "",
    ) -> None:
        """Turn the second factor off: password plus a TOTP or a recovery code.
        Secret, codes and every session of the user are erased."""
        await self.limits.take("revoke", user)
        await self.check_password(user, password)
        row = await AdminMfa.aget_or_none(user_id=user.id, status="active")
        if row is None:
            raise AdminUserError("Two-factor authentication is not on.")
        step = None if recovery.strip() else self.matching_step(user, row, code)
        async with current_database().atomic():
            if step is None:
                await self.spend(user, recovery)
            else:
                await self.claim_step(row, step)
            await self.erase(user)

    async def reset(self, user: AdminUser) -> None:
        """An operator's reset of a user who lost both the device and the codes."""
        async with current_database().atomic():
            await self.erase(user)

    # -- key rotation ------------------------------------------------------------

    async def reencrypt(self) -> tuple[int, int]:
        """Encrypt every stored secret with the active key; ``(moved, current)``.
        A secret whose key is not in the ring raises ``MfaKeyError`` and nothing
        after it is touched. Safe to run again and from several hosts."""
        ring = self.ring
        moved = 0
        for row in await AdminMfa.filter(key_id__ne=ring.active):
            plain = ring.open(row.secret, self.context(row.user_id))
            sealed = ring.seal(plain, self.context(row.user_id))
            moved += await AdminMfa.aupdate_where(
                {"id": row.id, "secret": row.secret},
                {"secret": sealed, "key_id": ring.active},
                returning=False,
            )
        return moved, await AdminMfa.filter(key_id=ring.active).acount()


__all__ = [
    "AdminMfaService",
    "Confirmed",
    "Enrollment",
    "MfaKeyError",
    "MfaLimits",
    "MfaUnavailable",
]
