"""Typed APIError details follow ResponseSettings datetime wire format."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any

from hinoki import Hinoki, Schema, errors, http
from hinoki.errors import ErrorEvent, ErrorSpec
from hinoki.fields import Field
from hinoki.http import Response
from hinoki.runtime.kiso import KisoWorker
from hinoki.settings import AppSettings, ResponseSettings
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

UTC_WHOLE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
UTC_MICRO = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
PLUS_TWO = datetime(2026, 1, 2, 5, 4, 5, 678901, tzinfo=timezone(timedelta(hours=2)))
NAIVE = datetime(2026, 1, 2, 3, 4, 5, 678901)


class WindowDetail(Schema):
    locked_at: Annotated[datetime, Field(alias="lockedAt")]
    expires_at: datetime
    local_at: datetime
    extra: dict[str, Any]


class InvoiceLocked(errors.Conflict):
    code = "invoice_locked"
    message = "The invoice is locked."
    details_schema = WindowDetail


DefinedLocked = errors.define(
    "DefinedLocked",
    code="defined_locked",
    status=409,
    message="Defined lock.",
    details=WindowDetail,
)

TableErrors = errors.define_many(
    {
        "table_locked": ErrorSpec(
            "table_locked", 409, "Table lock.", details=WindowDetail
        ),
    }
)


def _sample_detail() -> WindowDetail:
    return WindowDetail(
        locked_at=UTC_WHOLE,
        expires_at=UTC_MICRO,
        local_at=PLUS_TWO,
        extra={"naive": NAIVE},
    )


@http.get("/class-error", errors=(InvoiceLocked,))
async def class_error() -> dict[str, str]:
    raise InvoiceLocked(details=_sample_detail())


@http.get("/define-error", errors=(DefinedLocked,))
async def define_error() -> dict[str, str]:
    raise DefinedLocked(details=_sample_detail())


@http.get("/define-many-error", errors=(TableErrors.table_locked,))
async def define_many_error() -> dict[str, str]:
    raise TableErrors.table_locked(details=_sample_detail())


@http.get("/untyped-error")
async def untyped_error() -> dict[str, str]:
    raise errors.Conflict(
        "Untyped.",
        code="untyped_locked",
        details=[{"at": UTC_WHOLE, "local": PLUS_TWO, "naive": NAIVE}],
    )


def _make_app(
    wire: ResponseSettings | None = None,
    *,
    error_formatter: errors.ErrorFormatter | None = None,
) -> Hinoki:
    settings = AppSettings() if wire is None else AppSettings(response=wire)
    return Hinoki(
        settings=settings,
        include=[class_error, define_error, define_many_error, untyped_error],
        error_formatter=error_formatter,
    )


@asynccontextmanager
async def _serve_kiso(app: Hinoki) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=False)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_default_keeps_plus_zero_offset_on_asgi() -> None:
    app = _make_app()
    async with ASGIClient(app) as client:
        for path in ("/class-error", "/define-error", "/define-many-error"):
            reply = await client.get(path)
            assert reply.status == 409
            item = reply.body["details"][0]
            assert item["lockedAt"] == "2026-01-02T03:04:05+00:00"
            assert item["expires_at"] == "2026-01-02T03:04:05.678901+00:00"
            assert item["local_at"] == "2026-01-02T05:04:05.678901+02:00"
            assert item["extra"]["naive"] == "2026-01-02T03:04:05.678901"


async def test_utc_z_wire_format_on_asgi() -> None:
    app = _make_app(ResponseSettings(datetime_utc="Z"))
    async with ASGIClient(app) as client:
        for path in ("/class-error", "/define-error", "/define-many-error"):
            reply = await client.get(path)
            assert reply.status == 409
            item = reply.body["details"][0]
            assert item["lockedAt"] == "2026-01-02T03:04:05Z"
            assert item["expires_at"] == "2026-01-02T03:04:05.678901Z"
            assert item["local_at"] == "2026-01-02T05:04:05.678901+02:00"
            assert item["extra"]["naive"] == "2026-01-02T03:04:05.678901"

        untyped = await client.get("/untyped-error")
        assert untyped.status == 409
        assert untyped.body["details"] == [
            {
                "at": "2026-01-02T03:04:05Z",
                "local": "2026-01-02T05:04:05.678901+02:00",
                "naive": "2026-01-02T03:04:05.678901",
            }
        ]


async def test_utc_z_and_ms_precision_on_asgi() -> None:
    app = _make_app(ResponseSettings(datetime_utc="Z", datetime_precision="ms"))
    async with ASGIClient(app) as client:
        reply = await client.get("/class-error")
        assert reply.status == 409
        item = reply.body["details"][0]
        assert item["lockedAt"] == "2026-01-02T03:04:05Z"
        assert item["expires_at"] == "2026-01-02T03:04:05.678Z"
        assert item["local_at"] == "2026-01-02T05:04:05.678+02:00"
        assert item["extra"]["naive"] == "2026-01-02T03:04:05.678"


async def test_custom_error_formatter_receives_formatted_details() -> None:
    seen: list[list[dict[str, Any]] | None] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event.details)
        return Response(
            event.status,
            json.dumps({"code": event.code, "details": event.details}),
            content_type="application/json",
        )

    app = _make_app(ResponseSettings(datetime_utc="Z"), error_formatter=formatter)
    async with ASGIClient(app) as client:
        reply = await client.get("/class-error")
    assert reply.status == 409
    assert set(reply.body) == {"code", "details"}
    assert seen == [reply.body["details"]]
    item = reply.body["details"][0]
    assert item["lockedAt"] == "2026-01-02T03:04:05Z"
    assert item["expires_at"] == "2026-01-02T03:04:05.678901Z"
    assert item["local_at"] == "2026-01-02T05:04:05.678901+02:00"
    assert item["extra"]["naive"] == "2026-01-02T03:04:05.678901"


async def test_kiso_default_and_utc_z_wire_format() -> None:
    default_app = _make_app()
    async with _serve_kiso(default_app) as port:
        got = await fetch(port, "GET", "/class-error")
        assert got.status == 409
        item = json.loads(got.body)["details"][0]
        assert item["lockedAt"] == "2026-01-02T03:04:05+00:00"
        assert item["extra"]["naive"] == "2026-01-02T03:04:05.678901"

    z_app = _make_app(ResponseSettings(datetime_utc="Z"))
    async with _serve_kiso(z_app) as port:
        for path in ("/class-error", "/define-error", "/define-many-error"):
            got = await fetch(port, "GET", path)
            assert got.status == 409
            item = json.loads(got.body)["details"][0]
            assert item["lockedAt"] == "2026-01-02T03:04:05Z"
            assert item["expires_at"] == "2026-01-02T03:04:05.678901Z"
            assert item["local_at"] == "2026-01-02T05:04:05.678901+02:00"
            assert item["extra"]["naive"] == "2026-01-02T03:04:05.678901"
