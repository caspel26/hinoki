"""The generated-update resource as an importable target for ``hinoki serve``."""

import os

from hinoki import Hinoki, crud
from hinoki.api import API
from hinoki.db import DatabaseModule
from hinoki.resources import from_user, owned_by
from tests.crudinputerrorstest import (
    Archive,
    ArchiveOut,
    HookArchives,
    access,
)


@crud(
    Archive,
    path="/pick",
    read=ArchiveOut,
    access=access,
    scope=owned_by(Archive, "user_id", key=from_user("id")),
    fields=True,
)
class PickArchives(API): ...


app = Hinoki(
    include=[HookArchives, PickArchives],
    modules=[DatabaseModule(os.environ["CRUD_DB_URL"])],
)
