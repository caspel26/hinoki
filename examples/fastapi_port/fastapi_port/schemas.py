# hinoki import openapi: spec sha256=3590c2bc8f99859299263fec7913aa61e2699b145dc2e52eb8f1b0bd39046e96; do not edit, regenerated
from typing import Annotated

from hinoki import UNSET, Field, Unset
from hinoki.porting.fastapi import Schema


class ValidationError(Schema):
    loc: list[str | int]
    msg: str
    type_: Annotated[str, Field(alias="type")]


class HTTPValidationError(Schema):
    detail: list[ValidationError] | Unset = UNSET


class ItemIn(Schema):
    name: Annotated[str, Field(max_length=20)]
    qty: Annotated[int, Field(ge=1)]


class ItemOut(Schema):
    name: Annotated[str, Field(max_length=20)]
    qty: Annotated[int, Field(ge=1)]
    id: int


class NotFoundBody(Schema):
    detail: str


class ListItemsItemsGetQuery(Schema):
    limit: Annotated[int, Field(ge=1, le=100)] = 20
