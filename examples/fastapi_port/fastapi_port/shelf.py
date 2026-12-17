"""The data of the port: an in-memory shelf owned by a module.

The old application kept its items in a dictionary too (``old_app/main.py``), so
the port has the same answers without a database. A real port would adopt the
old database instead (see the guide, step 3). The shelf is opened when a worker
starts, never at import, and each worker has its own.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from hinoki.modules import Module, ModuleContext, Resource

from .schemas import ItemIn, ItemOut


class Shelf(Resource):
    def __init__(self) -> None:
        self.items: dict[int, ItemOut] = {1: ItemOut(id=1, name="tea", qty=2)}

    def first(self, limit: int) -> list[ItemOut]:
        return list(self.items.values())[:limit]

    def add(self, data: ItemIn) -> ItemOut:
        item = ItemOut(id=max(self.items, default=0) + 1, name=data.name, qty=data.qty)
        self.items[item.id] = item
        return item


class ShelfModule(Module):
    name = "shelf"

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        ctx.provide(Shelf, Shelf())
        yield
