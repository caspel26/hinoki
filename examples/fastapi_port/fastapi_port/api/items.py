# hinoki import openapi: spec sha256=3590c2bc8f99859299263fec7913aa61e2699b145dc2e52eb8f1b0bd39046e96; edit freely, a re-run only appends missing operations
from typing import Annotated, Literal  # noqa: F401

from fastapi_port import errors, schemas, security
from fastapi_port.shelf import Shelf
from hinoki import Field, Public, RouteGroup, http  # noqa: F401

items = RouteGroup(tags=("items",))


@items.get(
    "/items",
    operation_id="list_items_items_get",
    access=Public("the old API listed items without a dependency"),
)
async def list_items_items_get(
    shelf: Shelf, limit: Annotated[int, Field(ge=1, le=100)] = 20
) -> list[schemas.ItemOut]:
    "List Items\n\nThe items, in the order they were added."
    return shelf.first(limit)


@items.post(
    "/items",
    operation_id="create_item_items_post",
    status=201,
    access=security.httpbearer_access,
)
async def create_item_items_post(body: schemas.ItemIn, shelf: Shelf) -> schemas.ItemOut:
    "Create Item"
    return shelf.add(body)


@items.get(
    "/items/{item_id}",
    operation_id="read_item_items__item_id__get",
    access=Public("the old API read an item without a dependency"),
    errors=(errors.Http404,),
)
async def read_item_items_item_id_get(item_id: int, shelf: Shelf) -> schemas.ItemOut:
    "Read Item"
    item = shelf.items.get(item_id)
    if item is None:
        raise errors.Http404()
    return item
