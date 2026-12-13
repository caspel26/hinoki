"""One small application that answers the same JSON shapes on every encode path,
built with any ``ResponseSettings``: the subject of ``responsesettingstest``."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, timezone
from typing import Any

from hinoki import API, Hinoki, Schema, crud, http
from hinoki.db import Database, DatabaseModule
from hinoki.errors import APIError
from hinoki.orm import Model, field
from hinoki.pagination import (
    CursorPage,
    LimitOffsetPagination,
    OffsetPage,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.routing import Includable
from hinoki.settings import AppSettings, ResponseSettings

MICRO = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
PLUS_TWO = datetime(2026, 1, 2, 5, 4, 5, 678901, tzinfo=timezone(timedelta(hours=2)))
SUB_MILLI = datetime(2026, 1, 2, 3, 4, 5, 123, tzinfo=UTC)
WHOLE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
NAIVE = datetime(2026, 1, 2, 3, 4, 5, 678901)


class Stamp(Schema):
    name: str
    at: datetime
    local: datetime
    sub_milli: datetime
    whole: datetime
    maybe: datetime | None = None


class Gadget(Model, table="wire_gadgets"):
    id: int = field(primary_key=True)
    name: str
    seen_at: datetime


class GadgetOut(Schema):
    id: int
    name: str
    seen_at: datetime


@crud(Gadget, path="/gadgets", read=GadgetOut)
class Gadgets(API):
    pass


def items_count(page: Page[Any] | OffsetPage[Any]) -> dict[str, Any]:
    return {"items": page.items, "count": page.total}


by_offset = crud(
    Gadget,
    path="/enveloped",
    name="EnvelopedGadgets",
    read=GadgetOut,
    pagination=LimitOffsetPagination(2, 10, envelope=items_count),
)
by_page = crud(
    Gadget,
    path="/enveloped-page",
    name="EnvelopedPageGadgets",
    read=GadgetOut,
    pagination=PageNumberPagination(2, 10, envelope=items_count),
)


@http.get("/projected")
async def projected() -> Page[GadgetOut]:
    return await Gadget.all().order_by("id").apaginate_as(GadgetOut, PageParams(1, 20))


@http.get("/projected-list")
async def projected_list() -> list[GadgetOut]:
    return await Gadget.all().order_by("id").aproject(GadgetOut)


@http.get("/stamps")
async def stamps() -> list[Stamp]:
    return [
        Stamp(
            name="café",
            at=MICRO,
            local=PLUS_TWO,
            sub_milli=SUB_MILLI,
            whole=WHOLE,
        )
    ]


class Base(Schema):
    at: datetime


class Sub(Base):
    extra: str = "kept off the wire"


@http.get("/narrowed")
async def narrowed() -> list[Base]:
    return [Sub(at=MICRO)]


@http.get("/offset")
async def offset() -> OffsetPage[Base]:
    return OffsetPage([Base(at=MICRO)], 10, 0, 1)


@http.get("/cursor")
async def cursor() -> CursorPage[Base]:
    return CursorPage([Base(at=MICRO)], None, None, 10)


@http.get("/dict")
async def plain() -> dict[str, object]:
    return {
        "b": 1,
        "a": [1, 2.5, None, True],
        "nested": {"k": "v", "naive": NAIVE, "clock": time(1, 2, 3, 456789)},
        "when": MICRO,
        "e": [],
        "o": {},
    }


@http.get("/rows")
async def rows() -> list[dict[str, object]]:
    return [{"id": 1, "name": "uno", "ok": True}, {"id": 2, "name": "due", "ok": False}]


@http.get("/typed")
async def typed(n: int) -> dict[str, int]:
    return {"n": n}


@http.get("/gone")
async def gone() -> dict[str, int]:
    raise APIError("no such thing é", status=404, code="gone", details=[{"k": "v"}])


@http.get("/nothing", status=204)
async def nothing() -> None:
    return None


def build_app(
    wire: ResponseSettings | None = None,
    db_url: str = "",
    *,
    host: str = "localhost",
    openapi_url: str | None = None,
) -> Hinoki:
    class Settings(AppSettings):
        allowed_hosts: tuple[str, ...] = (host,)

    settings = Settings() if wire is None else Settings(response=wire)
    include: list[Includable] = [
        stamps,
        plain,
        rows,
        typed,
        gone,
        nothing,
        narrowed,
        offset,
        cursor,
    ]
    if db_url:
        include += [Gadgets, by_offset, by_page, projected, projected_list]
    return Hinoki(
        settings=settings,
        openapi_url=openapi_url,
        include=include,
        modules=[DatabaseModule(db_url)] if db_url else [],
    )


async def create_gadgets(db_url: str) -> None:
    """Create and fill the table the generated list reads."""
    database = await Database.connect(db_url, max_size=1, wait=1)
    try:
        await database.aexecute(
            "CREATE TABLE wire_gadgets (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "seen_at TIMESTAMP NOT NULL)"
        )
        await database.aexecute(
            "INSERT INTO wire_gadgets VALUES "
            "(1, 'caf\u00e9', '2026-01-02T03:04:05.678901Z'), "
            "(2, 'two', '2026-03-04T05:06:07.000000Z')"
        )
    finally:
        database.close()
