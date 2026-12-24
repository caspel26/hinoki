"""Accounts, sessions and grants of the admin's own users.

Passwords are Argon2id hashes. A session is a random token whose SHA-256 is stored,
so a stolen database cannot be replayed; the cookie holds the token itself. Every
function uses the database of the current context, like any model call, and nothing
runs at import.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from hinoki.admin.parts import Refusal
from hinoki.admin.users.limits import LoginWindow, UserBackoff
from hinoki.admin.users.models import (
    AdminGrant,
    AdminPendingSession,
    AdminSession,
    AdminUser,
)
from hinoki.crypto import HashingBusy, PasswordHasher
from hinoki.db import DatabaseError
from hinoki.orm.context import current_database
from hinoki.ratelimit import RateLimitPolicy
from hinoki.settings import AdminSettings
from hinoki.utils import utc_now

if TYPE_CHECKING:
    from hinoki.admin.users.mfa import AdminMfaService

log = logging.getLogger("hinoki.admin")

USERNAME = re.compile(r"[a-z0-9][a-z0-9_.@+-]{0,149}")
ACTIONS = ("view", "add", "change", "delete")
MAX_PENDING = 5  # sign-ins waiting for a second factor, per user
MAX_PASSWORD_BYTES = 1024  # a bound before hashing: Argon2 cost grows with input
TOUCH_SECONDS = 60  # last_seen is refreshed at most this often


class AdminUserError(Refusal, ValueError):
    """A username or password that the admin refuses; the message is for the person."""


class AdminAccounts:
    """Create users, check passwords, and open, resolve and close sessions.

    When ``login_limit`` is omitted, defaults to :class:`LoginWindow` (in-memory,
    per-worker, resets on restart). Multi-worker deployments should pass
    :class:`~hinoki.admin.users.limits.DatabaseLoginWindow` for a shared limit
    backed by ``hinoki_admin_rate_limits``.
    """

    def __init__(
        self,
        settings: AdminSettings | None = None,
        *,
        hasher: PasswordHasher | None = None,
        clock: Callable[[], datetime] = utc_now,
        login_limit: RateLimitPolicy | None = None,
    ) -> None:
        self.bound = settings is not None
        self.settings = settings or AdminSettings()
        self.login_limit: RateLimitPolicy = login_limit or LoginWindow()
        self.hasher = hasher or PasswordHasher()
        self.clock = clock
        self.decoy_hash: str | None = None
        self.backoff = UserBackoff()
        self._mfa: AdminMfaService | None = None

    def bind(self, settings: AdminSettings) -> None:
        """Take the app's session and password rules unless given at construction."""
        if not self.bound:
            self.settings = settings

    @property
    def mfa(self) -> AdminMfaService:
        """The second factor of these accounts (TOTP and recovery codes)."""
        if self._mfa is None:
            # Circular: the service imports AdminUserError from this module.
            from hinoki.admin.users.mfa import AdminMfaService  # noqa: PLC0415

            self._mfa = AdminMfaService(self)
        return self._mfa

    @property
    def decoy(self) -> str:
        """A hash to verify against for an unknown user, made on first use."""
        if self.decoy_hash is None:
            self.decoy_hash = self.hasher.hash("not-the-password-of-anyone")
        return self.decoy_hash

    # -- users ---------------------------------------------------------------

    def clean_username(self, username: str) -> str:
        name = username.strip().lower()
        if not USERNAME.fullmatch(name):
            raise AdminUserError(
                "A username is 1 to 150 letters, digits and . _ @ + - characters."
            )
        return name

    def check_password(self, password: str) -> None:
        least = self.settings.min_password_length
        if len(password) < least:
            raise AdminUserError(f"The password needs at least {least} characters.")
        if len(password.encode()) > MAX_PASSWORD_BYTES:
            raise AdminUserError("The password is too long.")

    async def create_user(
        self,
        username: str,
        password: str,
        *,
        superuser: bool = False,
        active: bool = True,
        hashed: str | None = None,
    ) -> AdminUser:
        """Create a user; ``hashed`` is a password already hashed with ``hash_password``
        (a caller that must not hash while it holds a database connection)."""
        name = self.clean_username(username)
        if hashed is None:
            self.check_password(password)
            hashed = await self.hasher.ahash(password)
        if await AdminUser.filter(username=name).acount():
            raise AdminUserError("That username is already taken.")
        return await AdminUser.acreate(
            username=name,
            password_hash=hashed,
            is_superuser=superuser,
            is_active=active,
            created_at=self.clock(),
        )

    async def hash_password(self, password: str) -> str:
        """Check a password against the rules and hash it, holding no connection."""
        self.check_password(password)
        return await self.hasher.ahash(password)

    async def set_password(
        self, user: AdminUser, password: str, *, hashed: str | None = None
    ) -> None:
        """Change a password and end every session of the user."""
        if hashed is None:
            hashed = await self.hash_password(password)
        async with current_database().atomic():
            user.password_hash = hashed
            await user.asave()
            await self.revoke_sessions(user)

    async def set_active(self, user: AdminUser, active: bool) -> None:
        """Activate or deactivate a user. Deactivating also ends every session, so
        reactivating never brings an old one back."""
        async with current_database().atomic():
            user.is_active = active
            await user.asave()
            if not active:
                await self.revoke_sessions(user)

    async def verify(self, username: str, password: str) -> AdminUser | None:
        """The active user when the password matches, else ``None``. The same work
        is done for an unknown name, so timing does not say who exists."""
        name = username.strip().lower()
        with self.backoff.attempt(name):
            return await self._verify(name, password)

    async def _verify(self, name: str, password: str) -> AdminUser | None:
        user = None
        if USERNAME.fullmatch(name) and len(password.encode()) <= MAX_PASSWORD_BYTES:
            user = await AdminUser.aget_or_none(username=name)
        stored = user.password_hash if user is not None else self.decoy
        genuine = await self.hasher.averify(password, stored)
        if user is None or not genuine or not user.is_active:
            self.backoff.failed(name)
            return None
        if not await self._maybe_rehash(user, password):
            self.backoff.failed(name)  # the password changed during this sign-in
            return None
        self.backoff.succeeded(name)
        return user

    async def _maybe_rehash(self, user: AdminUser, password: str) -> bool:
        """Upgrade the stored hash of a user whose password was just verified.
        ``False`` means the stored hash is no longer the one verified (the
        password was reset meanwhile), so the sign-in must not go on. A busy hasher
        or a failed write only postpones the upgrade to the next sign-in."""
        needs_rehash = getattr(self.hasher, "needs_rehash", None)
        verified = user.password_hash
        if not callable(needs_rehash) or not needs_rehash(verified):
            return True
        try:
            # The length rule (which applies when a password is set) must not turn
            # an upgrade into a failed sign-in.
            upgraded = await self.hasher.ahash(password)
            changed = await AdminUser.aupdate_where(
                {"id": user.id, "password_hash": verified},
                {"password_hash": upgraded},
                returning=False,
            )
        except (HashingBusy, DatabaseError):
            log.warning("admin: password hash upgrade postponed", exc_info=True)
            return True
        if changed:
            user.password_hash = upgraded
        return bool(changed)

    # -- sessions --------------------------------------------------------------

    @staticmethod
    def digest(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    @staticmethod
    def fingerprint(user: AdminUser) -> str:
        return hashlib.sha256(user.password_hash.encode()).hexdigest()

    async def open_session(self, user: AdminUser, user_agent: str = "") -> str:
        """A new session for ``user``; the returned token is the cookie value. It is
        bound to the password the user has now, so a later password change ends it."""
        token = secrets.token_urlsafe(32)
        now = self.clock()
        async with current_database().atomic():
            await AdminSession.acreate(
                token_hash=self.digest(token),
                user_id=user.id,
                created_at=now,
                expires_at=now + timedelta(hours=self.settings.session_hours),
                last_seen_at=now,
                user_agent=user_agent[:200],
                fingerprint=self.fingerprint(user),
            )
            user.last_login = now
            await user.asave()
        return token

    async def user_for(self, token: str) -> AdminUser | None:
        """The active user a live session belongs to; an expired one is removed."""
        if not token or len(token) > MAX_PASSWORD_BYTES:
            return None
        session = await AdminSession.aget_or_none(token_hash=self.digest(token))
        if session is None or not await self.live(session):
            return None
        user = await AdminUser.aget_or_none(id=session.user_id)
        if user is None or not user.is_active:
            return None
        return user if session.fingerprint == self.fingerprint(user) else None

    async def live(self, session: AdminSession) -> bool:
        """Whether the session is within both of its lifetimes; an ended one is
        deleted and a live one remembers it was just used."""
        now = self.clock()
        idle = timedelta(minutes=self.settings.idle_minutes)
        if now >= session.expires_at or now - session.last_seen_at >= idle:
            await AdminSession.filter(id=session.id).adelete()
            return False
        if (now - session.last_seen_at).total_seconds() >= TOUCH_SECONDS:
            await AdminSession.aupdate(id=session.id, last_seen_at=now, returning=False)
        return True

    async def close_session(self, token: str) -> None:
        """End the session, or the sign-in waiting for a second factor, of ``token``."""
        digest = self.digest(token)
        await AdminSession.filter(token_hash=digest).adelete()
        await AdminPendingSession.filter(token_hash=digest).adelete()

    async def revoke_sessions(
        self,
        user: AdminUser,
        *,
        keep: str | None = None,
        keep_pending: UUID | None = None,
    ) -> None:
        """End the user's sessions and pending sign-ins, except the session holding
        ``keep`` and the pending sign-in ``keep_pending``."""
        if keep:
            await AdminSession.filter(
                user_id=user.id, token_hash__ne=self.digest(keep)
            ).adelete()
        else:
            await AdminSession.filter(user_id=user.id).adelete()
        if keep_pending:
            await AdminPendingSession.filter(
                user_id=user.id, id__ne=keep_pending
            ).adelete()
        else:
            await AdminPendingSession.filter(user_id=user.id).adelete()

    async def purge_expired(self) -> int:
        """Delete sessions and pending sign-ins past their expiry; returns how many."""
        now = self.clock()
        await AdminPendingSession.filter(expires_at__lte=now).adelete()
        return await AdminSession.filter(expires_at__lte=now).adelete()

    async def session_age(self, token: str) -> timedelta | None:
        """How long ago the session holding ``token`` was opened."""
        session = await AdminSession.aget_or_none(token_hash=self.digest(token))
        return None if session is None else self.clock() - session.created_at

    # -- sign-ins that owe a second factor ----------------------------------------

    async def open_pending(self, user: AdminUser, kind: str) -> str:
        """A restricted sign-in, ``mfa`` (a code is owed) or ``enroll`` (a second
        factor must be set up), that reaches only the second-factor pages. It lives
        in its own table, so nothing that reads ``AdminSession`` accepts it."""
        token = secrets.token_urlsafe(32)
        now = self.clock()
        minutes = self.settings.mfa_pending_minutes
        async with current_database().atomic():
            held = AdminPendingSession.filter(user_id=user.id)
            if await held.acount() >= MAX_PENDING:
                await held.adelete()
            await AdminPendingSession.acreate(
                token_hash=self.digest(token),
                user_id=user.id,
                kind=kind,
                created_at=now,
                expires_at=now + timedelta(minutes=minutes),
                fingerprint=self.fingerprint(user),
            )
        return token

    async def pending_for(
        self, token: str
    ) -> tuple[AdminUser, AdminPendingSession] | None:
        """The active user and the live pending sign-in of ``token``, else ``None``."""
        sane = bool(token) and len(token) <= MAX_PASSWORD_BYTES
        pending = (
            await AdminPendingSession.aget_or_none(token_hash=self.digest(token))
            if sane
            else None
        )
        if pending is not None and self.clock() >= pending.expires_at:
            await AdminPendingSession.filter(id=pending.id).adelete()
            return None
        user = await AdminUser.aget_or_none(id=pending.user_id) if pending else None
        if pending is None or user is None or not user.is_active:
            return None
        return (
            (user, pending) if pending.fingerprint == self.fingerprint(user) else None
        )

    # -- grants ------------------------------------------------------------------

    async def grants(self, user_id: UUID) -> frozenset[tuple[str, str]]:
        rows = await AdminGrant.filter(user_id=user_id)
        return frozenset((row.model, row.action) for row in rows)

    async def set_grants(
        self, user: AdminUser, grants: set[tuple[str, str]] | frozenset[tuple[str, str]]
    ) -> None:
        """Replace the user's grants with exactly ``grants`` (one transaction)."""
        for _model, action in grants:
            if action not in ACTIONS:
                raise AdminUserError(f"Unknown permission {action!r}.")
        async with current_database().atomic():
            await AdminGrant.filter(user_id=user.id).adelete()
            for model, action in sorted(grants):
                await AdminGrant.acreate(user_id=user.id, model=model, action=action)
