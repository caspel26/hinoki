# hinoki import openapi: spec sha256=8e4ef1d51b1823b34645c63b327a7548e39a3d93c1e4c73352594fc69b11ee23; edit freely, a re-run only appends missing operations
from typing import Annotated, Literal  # noqa: F401

from hinoki import Field, Public, RouteGroup, http  # noqa: F401
from ninja_port import errors, schemas, security
from ninja_port.library import Library

books = RouteGroup(tags=("books",))


@books.get(
    "/api/books",
    operation_id="api_list_books",
    access=Public("the old API listed books without auth"),
)
async def api_list_books(
    library: Library,
    limit: Annotated[int, Field(ge=1)] = 100,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> schemas.PagedBookOut:
    "List Books"
    items = library.page(limit, offset)
    return schemas.PagedBookOut(items=items, count=len(library.books))


@books.post(
    "/api/books",
    operation_id="api_create_book",
    status=201,
    access=security.http_bearer_access,
)
async def api_create_book(payload: schemas.BookIn, library: Library) -> schemas.BookOut:
    "Create Book"
    return library.add(payload)


@books.get(
    "/api/books/{book_id}",
    operation_id="api_read_book",
    access=Public("the old API read a book without auth"),
    errors=(errors.Http404,),
)
async def api_read_book(book_id: int, library: Library) -> schemas.BookOut:
    "Read Book"
    book = library.books.get(book_id)
    if book is None:
        raise errors.Http404()
    return book
