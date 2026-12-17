"""The old Pantry API, as it ran before the port.

This is source to read, not code to run: it imports FastAPI and pydantic, which
Hinoki does not depend on and no test here imports. ``openapi.json`` next to it
is the document this application describes.
"""

from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

app = FastAPI(title="Pantry")
bearer = HTTPBearer()


class ItemIn(BaseModel):
    name: str = Field(max_length=20)
    qty: int = Field(ge=1)


class ItemOut(ItemIn):
    id: int


class NotFoundBody(BaseModel):
    detail: str


ITEMS: dict[int, ItemOut] = {1: ItemOut(id=1, name="tea", qty=2)}


def check_token(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)],
) -> None:
    if credentials.credentials != "demo-token":
        raise HTTPException(status_code=401, detail="Invalid token")


@app.get("/items", response_model=list[ItemOut], tags=["items"])
async def list_items(limit: Annotated[int, Query(ge=1, le=100)] = 20):
    """The items, in the order they were added."""
    return list(ITEMS.values())[:limit]


@app.post(
    "/items",
    response_model=ItemOut,
    status_code=201,
    tags=["items"],
    dependencies=[Depends(check_token)],
)
async def create_item(item: ItemIn):
    new = ItemOut(id=max(ITEMS, default=0) + 1, **item.model_dump())
    ITEMS[new.id] = new
    return new


@app.get(
    "/items/{item_id}",
    response_model=ItemOut,
    responses={404: {"model": NotFoundBody}},
    tags=["items"],
)
async def read_item(item_id: int):
    if item_id not in ITEMS:
        raise HTTPException(status_code=404, detail="Item not found")
    return ITEMS[item_id]
