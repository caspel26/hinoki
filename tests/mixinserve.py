"""The mixin resources of ``crudactionstest`` as a ``hinoki serve`` target."""

import os

from hinoki import Hinoki
from hinoki.db import DatabaseModule
from tests.crudactionstest import (
    AuditAfter,
    AuditInside,
    Docs,
    Folders,
    Members,
    Tickets,
)

app = Hinoki(
    include=[Tickets, Members, Folders, Docs, AuditInside, AuditAfter],
    modules=[DatabaseModule(os.environ["CRUD_DB_URL"])],
)
