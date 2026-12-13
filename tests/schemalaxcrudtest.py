"""A generated CRUD with a lax create schema: the native plan declines."""

from __future__ import annotations

from pathlib import Path

from hinoki import Hinoki, Schema, crud, db
from hinoki.db import DatabaseModule
from hinoki.orm import Model, field, pk
from hinoki.runtime.pipeline import Pipeline
from hinoki.runtime.servercore import build_server_core
from hinoki.schema import Coerce, SchemaConfig
from hinoki.testing import ASGIClient


@db.table("lax_item")
class LaxItem(Model):
    id: int = pk()
    quantity: int = field(default=0)


class LaxCreate(Schema, config=SchemaConfig(coerce=Coerce.LAX)):
    id: int
    quantity: int


class StrictCreate(Schema):
    id: int
    quantity: int


class ItemRead(Schema):
    id: int
    quantity: int


async def create_table(db_url: str) -> None:
    opened = await db.Database.connect(db_url)
    try:
        await opened.aexecute(
            "CREATE TABLE lax_item (id INTEGER PRIMARY KEY, quantity INTEGER NOT NULL)"
        )
    finally:
        opened.close()


async def test_a_lax_create_declines_the_native_plan_and_still_reads_lax(
    tmp_path: Path,
) -> None:
    db_url = f"sqlite://{tmp_path / 'lax.sqlite3'}"
    await create_table(db_url)
    lax = crud(
        LaxItem,
        path="/lax",
        name="LaxItemCrud",
        create=LaxCreate,
        read=ItemRead,
        public_writes=True,
    )
    strict = crud(
        LaxItem,
        path="/strict",
        name="StrictItemCrud",
        create=StrictCreate,
        read=ItemRead,
        public_writes=True,
    )
    app = Hinoki(include=[lax, strict], modules=[DatabaseModule(db_url)])
    pipeline = Pipeline(app)
    build_server_core(pipeline)

    chosen = {
        (b.route.method, b.route.path): (sel, reason)
        for b, sel, reason in zip(
            pipeline.bindings,
            pipeline.crud_plan_selections,
            pipeline.crud_plan_reasons,
            strict=True,
        )
    }
    selection, reason = chosen[("POST", "/lax")]
    assert selection is None
    assert reason == "lax_schema"
    assert chosen[("POST", "/strict")][1] == "eligible"

    async with ASGIClient(app) as client:
        accepted = await client.post("/lax", json={"id": 1, "quantity": "7"})
        refused = await client.post("/strict", json={"id": 1, "quantity": "7"})
    assert accepted.status == 201
    assert accepted.body["quantity"] == 7
    assert refused.status == 422
