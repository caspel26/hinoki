"""The admin's own users: accounts, sessions and per-model grants.

Optional and explicit. Register the tables as an app and apply their migrations
(``hinoki app add admin --models hinoki.admin.users.models --migrations
hinoki.admin.users.migrations``, then ``hinoki migrations apply``); importing this
package never touches a database.
"""

from pathlib import Path

from hinoki.admin.users.models import (
    AdminGrant,
    AdminMfa,
    AdminPendingSession,
    AdminRecoveryCode,
    AdminSession,
    AdminUser,
)
from hinoki.admin.users.service import AdminAccounts, AdminUserError


def migrations_path() -> Path:
    """The directory of the admin users' checked-in migrations."""
    return Path(__file__).parent / "migrations"


__all__ = [
    "AdminAccounts",
    "AdminGrant",
    "AdminMfa",
    "AdminPendingSession",
    "AdminRecoveryCode",
    "AdminSession",
    "AdminUser",
    "AdminUserError",
    "migrations_path",
]
