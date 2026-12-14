"""Reseller-style list (two rows, six fields) for the envelope A/B: ``VARIANT=typed``
answers with the ``ItemsPage`` envelope, ``VARIANT=dict`` with a dictionary callback."""

from __future__ import annotations

import os
from datetime import datetime
from uuid import UUID

from hinoki import API, Hinoki, Schema, crud
from hinoki.db import DatabaseModule
from hinoki.orm import Model, uuid_pk
from hinoki.pagination import ItemsPage, Page, PageNumberPagination

DATABASE_URL = os.environ.get(
    "ENVELOPE_DATABASE_URL", "postgres://postgres@127.0.0.1:55432/envbench"
)


class Reseller(Model, table="envelope_bench_resellers"):
    id: UUID = uuid_pk()
    name: str
    description: str
    external_code: str
    created_at: datetime
    updated_at: datetime


class ResellerOut(Schema):
    id: UUID
    name: str
    description: str
    external_code: str
    created_at: datetime
    updated_at: datetime


def dict_envelope(page: Page[ResellerOut]) -> dict[str, object]:
    return {"items": page.items, "count": page.total}


def make(variant: str) -> Hinoki:
    pages = PageNumberPagination(
        page_size=100,
        max_page_size=100,
        cap_page_size=True,
        envelope=ItemsPage if variant == "typed" else dict_envelope,
    )

    @crud(
        Reseller,
        path="/resellers",
        read=ResellerOut,
        pagination=pages,
        stable_order=False,
    )
    class Resellers(API):
        pass

    return Hinoki(include=[Resellers], modules=[DatabaseModule(DATABASE_URL)])


app = make(os.environ.get("VARIANT", "typed"))
