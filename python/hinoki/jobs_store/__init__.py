"""The table behind ``hinoki.jobs.DatabaseJobBackend``.

Optional and explicit. Register it as an app and apply its migration
(``hinoki app add jobs --models hinoki.jobs_store.models --migrations
hinoki.jobs_store.migrations``, then ``hinoki migrations apply jobs``);
importing this package never touches a database.
"""

from hinoki.jobs_store.models import JobRow

__all__ = ["JobRow"]
