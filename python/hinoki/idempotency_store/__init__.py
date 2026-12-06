"""The table behind ``hinoki.idempotency.DatabaseIdempotency``.

Optional and explicit. Register it as an app and apply its migration
(``hinoki app add idempotency --models hinoki.idempotency_store.models --migrations
hinoki.idempotency_store.migrations``, then ``hinoki migrations apply idempotency``);
importing this package never touches a database.
"""

from hinoki.idempotency_store.models import IdempotencyKeyRow

__all__ = ["IdempotencyKeyRow"]
