# hinoki import openapi: spec sha256=8e4ef1d51b1823b34645c63b327a7548e39a3d93c1e4c73352594fc69b11ee23; do not edit, regenerated
from typing import Annotated

from hinoki import UNSET, Field, Unset  # noqa: F401
from hinoki.porting.django_ninja import Schema


class BookIn(Schema):
    title: Annotated[str, Field(max_length=80)]
    pages: Annotated[int, Field(ge=1)]


class BookOut(Schema):
    id: int
    title: Annotated[str, Field(max_length=80)]
    pages: Annotated[int, Field(ge=1)]


class ErrorOut(Schema):
    detail: str


class PagedBookOut(Schema):
    items: list[BookOut]
    count: int


class ApiListBooksQuery(Schema):
    limit: Annotated[int, Field(ge=1)] = 100
    offset: Annotated[int, Field(ge=0)] = 0
