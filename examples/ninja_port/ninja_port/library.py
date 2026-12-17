"""The data of the port: an in-memory library owned by a module.

The old application kept its books in a dictionary too (``old_app/api.py``), so
the port has the same answers without a database. A real port would adopt the old
database instead (see the guide, step 3). The library is opened when a worker
starts, never at import, and each worker has its own.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from hinoki.modules import Module, ModuleContext, Resource

from .schemas import BookIn, BookOut


class Library(Resource):
    def __init__(self) -> None:
        self.books: dict[int, BookOut] = {
            1: BookOut(id=1, title="The Pillow Book", pages=240)
        }

    def page(self, limit: int, offset: int) -> list[BookOut]:
        return list(self.books.values())[offset : offset + limit]

    def add(self, data: BookIn) -> BookOut:
        book = BookOut(
            id=max(self.books, default=0) + 1, title=data.title, pages=data.pages
        )
        self.books[book.id] = book
        return book


class LibraryModule(Module):
    name = "library"

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        ctx.provide(Library, Library())
        yield
