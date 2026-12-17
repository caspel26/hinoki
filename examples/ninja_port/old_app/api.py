"""The old Library API, as it ran before the port.

This is source to read, not code to run: it imports Django and django-ninja, which
Hinoki does not depend on and no test here imports. ``openapi.json`` next to it is
the document this application describes.
"""

from ninja import Field, NinjaAPI, Schema
from ninja.errors import HttpError
from ninja.pagination import LimitOffsetPagination, paginate
from ninja.security import HttpBearer

api = NinjaAPI(title="Library")


class BookIn(Schema):
    title: str = Field(max_length=80)
    pages: int = Field(ge=1)


class BookOut(BookIn):
    id: int


class ErrorOut(Schema):
    detail: str


class Bearer(HttpBearer):
    def authenticate(self, request, token):
        return token if token == "demo-token" else None


BOOKS: dict[int, BookOut] = {1: BookOut(id=1, title="The Pillow Book", pages=240)}


@api.get("/books", response=list[BookOut], tags=["books"])
@paginate(LimitOffsetPagination)
def list_books(request):
    return list(BOOKS.values())


@api.post("/books", response={201: BookOut}, auth=Bearer(), tags=["books"])
def create_book(request, payload: BookIn):
    book = BookOut(id=max(BOOKS, default=0) + 1, **payload.dict())
    BOOKS[book.id] = book
    return 201, book


@api.get("/books/{book_id}", response={200: BookOut, 404: ErrorOut}, tags=["books"])
def read_book(request, book_id: int):
    if book_id not in BOOKS:
        raise HttpError(404, "Book not found")
    return BOOKS[book_id]
