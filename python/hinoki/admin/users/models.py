"""Tables of the admin's users. Their names are fixed, so a class rename never
moves them; the checked-in migrations of this package create them."""

from datetime import datetime
from typing import ClassVar
from uuid import UUID, uuid4

from hinoki import db
from hinoki.orm import Model, OnDelete, field, foreign_key, pk
from hinoki.orm.relations import Related
from hinoki.utils import utc_now


class AdminUser(Model, table="hinoki_admin_users"):
    id: UUID = pk(default_factory=uuid4)
    username: str = field(unique=True, max_length=150)
    password_hash: str = field(max_length=255)
    is_active: bool = True
    is_superuser: bool = False
    created_at: datetime = field(default_factory=utc_now)
    last_login: datetime | None = None
    sessions: ClassVar["Related[list[AdminSession]]"]
    grants: ClassVar["Related[list[AdminGrant]]"]
    recovery_codes: ClassVar["Related[list[AdminRecoveryCode]]"]

    def __repr__(self) -> str:
        """Without the password hash, so a traceback or a log line never carries it."""
        return (
            f"AdminUser(username={self.username!r}, is_superuser={self.is_superuser})"
        )


@db.indexed("user_id")
class AdminSession(Model, table="hinoki_admin_sessions"):
    id: UUID = pk(default_factory=uuid4)
    token_hash: str = field(
        unique=True, max_length=64, repr=False
    )  # SHA-256 of the cookie value
    user_id: UUID = foreign_key(
        AdminUser, on_delete=OnDelete.CASCADE, related_name="sessions"
    )
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime = field(default_factory=utc_now)
    last_seen_at: datetime = field(default_factory=utc_now)
    user_agent: str = field(default="", max_length=200)
    # SHA-256 of the user's password hash when the session opened: a changed
    # password, even one made while a sign-in was in flight, ends the session.
    fingerprint: str = field(default="", max_length=64)


@db.indexed("user_id")
class AdminPendingSession(Model, table="hinoki_admin_pending_sessions"):
    """A password-only sign-in that owes a second factor (``mfa``) or must set one
    up first (``enroll``). It lives in its own table, so no admin route that reads
    ``AdminSession`` can ever accept it; it reaches the second-factor pages and
    sign-out only, and ends after ``admin.mfa_pending_minutes``."""

    id: UUID = pk(default_factory=uuid4)
    token_hash: str = field(unique=True, max_length=64, repr=False)
    user_id: UUID = foreign_key(
        AdminUser, on_delete=OnDelete.CASCADE, related_name="pending_sessions"
    )
    kind: str = field(max_length=8)
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime = field(default_factory=utc_now)
    fingerprint: str = field(default="", max_length=64)


class AdminMfa(Model, table="hinoki_admin_mfa"):
    """A user's second factor: one TOTP secret, encrypted with a versioned key of
    ``admin.mfa_keys`` (never stored in clear), pending until a first code confirms
    it. ``last_step`` is the newest time step already accepted, which is how a
    replayed code is refused whichever worker receives it."""

    id: UUID = pk(default_factory=uuid4)
    user_id: UUID = foreign_key(
        AdminUser, on_delete=OnDelete.CASCADE, related_name="mfa_row", unique=True
    )
    secret: str = field(max_length=512)  # v1.<key id>.<AES-256-GCM sealed secret>
    key_id: str = field(max_length=32)  # the key that sealed it, for rotation
    status: str = field(default="pending", max_length=8)  # pending or active
    expires_at: datetime | None = None  # a pending secret is void after this
    last_step: int = 0
    created_at: datetime = field(default_factory=utc_now)
    confirmed_at: datetime | None = None

    def __repr__(self) -> str:
        return f"AdminMfa(user_id={self.user_id}, status={self.status!r})"


@db.indexed("user_id")
class AdminRecoveryCode(Model, table="hinoki_admin_recovery_codes"):
    """One single-use recovery code, kept as a SHA-256 digest bound to its user. A
    code is spent by one conditional update of ``used_at``."""

    id: UUID = pk(default_factory=uuid4)
    user_id: UUID = foreign_key(
        AdminUser, on_delete=OnDelete.CASCADE, related_name="recovery_codes"
    )
    code_hash: str = field(max_length=64, repr=False)
    used_at: datetime | None = None


@db.indexed("user_id")
class AdminGrant(
    Model, table="hinoki_admin_grants", unique=[("user_id", "model", "action")]
):
    id: UUID = pk(default_factory=uuid4)
    user_id: UUID = foreign_key(
        AdminUser, on_delete=OnDelete.CASCADE, related_name="grants"
    )
    model: str = field(max_length=80)  # the admin slug of the model
    action: str = field(max_length=20)  # view, add, change or delete


@db.indexed("started_at")
class LoginWindowRow(Model, table="hinoki_admin_login_windows"):
    """One sign-in window of the shared limiter: a digest of the client, when the
    window started and how many attempts it counted."""

    key: str = field(primary_key=True, max_length=64)
    started_at: datetime = field(default_factory=utc_now)
    count: int = 0


@db.indexed("state")
class AdminRateLimitRow(Model, table="hinoki_admin_rate_limits"):
    """One bucket of the shared limiter: the SHA-256 digest of the client and
    route, and the limiter's own state. The limiter writes it in native code; the
    index on ``state`` serves its sweep of expired buckets."""

    bucket: str = field(primary_key=True, max_length=64)
    state: int = 0
