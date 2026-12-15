"""The table behind ``hinoki.mailqueue.EmailQueue``.

Optional and explicit. Register it as an app and apply its migration
(``hinoki app add mailqueue --models hinoki.mailqueue_store.models --migrations
hinoki.mailqueue_store.migrations``, then ``hinoki migrations apply mailqueue``);
importing this package never touches a database.
"""

from hinoki.mailqueue_store.models import EmailOutboxRow

__all__ = ["EmailOutboxRow"]
