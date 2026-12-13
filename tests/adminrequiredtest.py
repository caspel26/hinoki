"""Creating a row whose required column the admin form cannot set."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlencode

from hinoki import Access, Hinoki
from hinoki.admin import Admin
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, OnDelete, field, foreign_key, use_database
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open
from tests.adminusersuitest import FORM


class Owner(Model, table="rq_owners"):
    id: int = field(primary_key=True)


class Item(Model, table="rq_items"):
    id: int = field(primary_key=True)
    owner_id: int = foreign_key(Owner, on_delete=OnDelete.RESTRICT)


async def test_a_required_key_to_an_unregistered_model_is_refused_on_the_form(
    tmp_path: Path,
) -> None:
    site = Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)
    site.register(Item, slug="items")  # Owner is not registered: read-only field
    url = f"sqlite://{tmp_path / 'required.sqlite3'}"
    database = await Database.connect(url, max_size=2)
    await database.aexecute("CREATE TABLE rq_owners (id integer PRIMARY KEY)")
    await database.aexecute(
        "CREATE TABLE rq_items (id integer PRIMARY KEY, owner_id integer NOT NULL)"
    )
    app = Hinoki(include=[site], modules=[DatabaseModule(url, max_size=2)])
    try:
        with use_database(database):
            async with ASGIClient(app) as client:
                page = await client.get("/admin/items/add")
                found = re.search(r'name="csrf" value="([^"]+)"', page.raw.decode())
                assert found is not None
                csrf = found.group(1)
                reply = await client.post(
                    "/admin/items/add",
                    body=urlencode({"csrf": csrf, "id": "1", "owner_id": "7"}).encode(),
                    headers={**FORM, "cookie": f"hinoki_csrf={csrf}"},
                )
            count = await Item.all().acount()
    finally:
        database.close()

    assert reply.status == 422
    assert "Cannot create: no value for owner_id." in reply.raw.decode()
    assert count == 0
