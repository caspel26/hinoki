"""Per-field, per-Schema and per-APIError datetime wire format overrides."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, time, timedelta, timezone
from typing import Annotated, Any

import pytest

from hinoki import Hinoki, Schema, errors, http
from hinoki.computed import computed_field
from hinoki.core import dump_for_storage, encode_json
from hinoki.errors import ErrorEvent, ErrorSpec, RegistrationError
from hinoki.fields import Field
from hinoki.http import Response
from hinoki.runtime.kiso import KisoWorker
from hinoki.schemaconfig import SchemaConfig
from hinoki.settings import AppSettings, ResponseSettings
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

UTC_WHOLE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
UTC_MICRO = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
PLUS_TWO = datetime(2026, 1, 2, 5, 4, 5, 678901, tzinfo=timezone(timedelta(hours=2)))
CLOCK = time(1, 2, 3, 456789, tzinfo=UTC)


@asynccontextmanager
async def _serve_kiso(
    app: Hinoki, *, native_dispatch: bool = True
) -> AsyncIterator[int]:
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=native_dispatch)
    port = await worker.start()
    try:
        yield port
    finally:
        await worker.stop()


async def test_per_schema_and_per_field_override_app_default_on_asgi_and_kiso() -> None:
    class MixedOut(Schema, config=SchemaConfig(datetime_utc="Z")):
        from_schema: datetime
        back_to_offset: Annotated[datetime, Field(datetime_utc="+00:00")]
        millis_z: Annotated[datetime, Field(datetime_precision="ms")]
        millis_offset: Annotated[
            datetime, Field(datetime_utc="+00:00", datetime_precision="ms")
        ]
        assigned_offset: datetime = Field(datetime_utc="+00:00")
        local: datetime
        clock: Annotated[time, Field(datetime_precision="ms")]
        stamps: list[Annotated[datetime, Field(datetime_utc="+00:00")]]

        @computed_field
        def computed_ms(self) -> Annotated[datetime, Field(datetime_precision="ms")]:
            return self.from_schema

    class PlainOut(Schema):
        at: datetime

    @http.get("/mixed")
    async def mixed() -> MixedOut:
        return MixedOut(
            from_schema=UTC_MICRO,
            back_to_offset=UTC_MICRO,
            millis_z=UTC_MICRO,
            millis_offset=UTC_MICRO,
            assigned_offset=UTC_MICRO,
            local=PLUS_TWO,
            clock=CLOCK,
            stamps=[UTC_MICRO],
        )

    @http.get("/plain")
    async def plain() -> PlainOut:
        return PlainOut(at=UTC_MICRO)

    expected_mixed = {
        "from_schema": "2026-01-02T03:04:05.678901Z",
        "back_to_offset": "2026-01-02T03:04:05.678901+00:00",
        "millis_z": "2026-01-02T03:04:05.678Z",
        "millis_offset": "2026-01-02T03:04:05.678+00:00",
        "assigned_offset": "2026-01-02T03:04:05.678901+00:00",
        "local": "2026-01-02T05:04:05.678901+02:00",
        "clock": "01:02:03.456+00:00",
        "stamps": ["2026-01-02T03:04:05.678901+00:00"],
        "computed_ms": "2026-01-02T03:04:05.678Z",
    }
    expected_plain = {"at": "2026-01-02T03:04:05.678901+00:00"}

    sample = MixedOut(
        from_schema=UTC_MICRO,
        back_to_offset=UTC_MICRO,
        millis_z=UTC_MICRO,
        millis_offset=UTC_MICRO,
        assigned_offset=UTC_MICRO,
        local=PLUS_TWO,
        clock=CLOCK,
        stamps=[UTC_MICRO],
    )
    # Schema.dump() agrees with wire output; storage dump keeps full precision.
    assert sample.dump() == expected_mixed
    stored = dump_for_storage(sample)
    assert stored["from_schema"] == "2026-01-02T03:04:05.678901+00:00"
    assert stored["millis_z"] == "2026-01-02T03:04:05.678901+00:00"
    assert stored["clock"] == "01:02:03.456789+00:00"

    # Default output without overrides is byte-identical.
    assert (
        encode_json(PlainOut(at=UTC_MICRO))
        == b'{"at":"2026-01-02T03:04:05.678901+00:00"}'
    )

    app = Hinoki(include=[mixed, plain])
    async with ASGIClient(app) as client:
        assert (await client.get("/mixed")).body == expected_mixed
        assert (await client.get("/plain")).body == expected_plain

    for native in (True, False):
        async with _serve_kiso(app, native_dispatch=native) as port:
            got_mixed = await fetch(port, "GET", "/mixed")
            got_plain = await fetch(port, "GET", "/plain")
            assert json.loads(got_mixed.body) == expected_mixed
            assert json.loads(got_plain.body) == expected_plain


async def test_response_schema_and_error_details_differ_in_same_app() -> None:
    class NormalOut(Schema):
        created_at: datetime

    class ConflictSession(Schema):
        created_at: datetime

    class ConflictDetail(Schema):
        session: ConflictSession

    class SessionInProgress(errors.Conflict):
        code = "session_in_progress"
        message = "Session already in progress."
        details_schema = ConflictDetail
        datetime_utc = "Z"

    DefinedConflict = errors.define(
        "DefinedConflict",
        code="defined_conflict",
        status=409,
        message="Defined conflict.",
        details=ConflictDetail,
        datetime_utc="Z",
        datetime_precision="ms",
    )

    TableErrors = errors.define_many(
        {
            "table_conflict": ErrorSpec(
                "table_conflict",
                409,
                "Table conflict.",
                details=ConflictDetail,
                datetime_utc="Z",
            ),
        }
    )

    @http.get("/ok")
    async def ok_route() -> NormalOut:
        return NormalOut(created_at=UTC_MICRO)

    @http.get("/err-class", errors=(SessionInProgress,))
    async def err_class() -> NormalOut:
        raise SessionInProgress(
            details=ConflictDetail(session=ConflictSession(created_at=UTC_MICRO))
        )

    @http.get("/err-define", errors=(DefinedConflict,))
    async def err_define() -> NormalOut:
        raise DefinedConflict(
            details=ConflictDetail(session=ConflictSession(created_at=UTC_MICRO))
        )

    @http.get("/err-table", errors=(TableErrors.table_conflict,))
    async def err_table() -> NormalOut:
        raise TableErrors.table_conflict(
            details=ConflictDetail(session=ConflictSession(created_at=UTC_MICRO))
        )

    app = Hinoki(include=[ok_route, err_class, err_define, err_table])
    async with ASGIClient(app) as client:
        ok_reply = await client.get("/ok")
        assert ok_reply.status == 200
        assert ok_reply.body == {"created_at": "2026-01-02T03:04:05.678901+00:00"}

        err_reply = await client.get("/err-class")
        assert err_reply.status == 409
        assert err_reply.body["details"] == [
            {"session": {"created_at": "2026-01-02T03:04:05.678901Z"}}
        ]

        def_reply = await client.get("/err-define")
        assert def_reply.status == 409
        assert def_reply.body["details"] == [
            {"session": {"created_at": "2026-01-02T03:04:05.678Z"}}
        ]

        tbl_reply = await client.get("/err-table")
        assert tbl_reply.status == 409
        assert tbl_reply.body["details"] == [
            {"session": {"created_at": "2026-01-02T03:04:05.678901Z"}}
        ]

    async with _serve_kiso(app, native_dispatch=True) as port:
        assert json.loads((await fetch(port, "GET", "/ok")).body) == {
            "created_at": "2026-01-02T03:04:05.678901+00:00"
        }
        assert json.loads((await fetch(port, "GET", "/err-class")).body)["details"] == [
            {"session": {"created_at": "2026-01-02T03:04:05.678901Z"}}
        ]


async def test_nearest_wins_precedence_field_over_schema_over_error_over_app() -> None:
    class InnerDetail(Schema, config=SchemaConfig(datetime_utc="+00:00")):
        from_schema: datetime
        from_field: Annotated[
            datetime, Field(datetime_utc="Z", datetime_precision="us")
        ]

    class OuterDetail(Schema):
        inherited_from_error: datetime
        inner: InnerDetail

    class LayeredError(errors.Conflict):
        code = "layered"
        message = "Layered."
        details_schema = OuterDetail
        datetime_utc = "Z"

    seen: list[list[dict[str, Any]] | None] = []

    def formatter(event: ErrorEvent) -> Response | None:
        seen.append(event.details)
        return None

    @http.get("/layered", errors=(LayeredError,))
    async def layered() -> dict[str, str]:
        raise LayeredError(
            details=OuterDetail(
                inherited_from_error=UTC_MICRO,
                inner=InnerDetail(from_schema=UTC_MICRO, from_field=UTC_MICRO),
            )
        )

    # App sets datetime_utc="+00:00", datetime_precision="ms".
    # LayeredError sets datetime_utc="Z" (inherits precision="ms" from app).
    # InnerDetail sets datetime_utc="+00:00" (inherits precision="ms" from app).
    # InnerDetail.from_field sets datetime_utc="Z", datetime_precision="us".
    app = Hinoki(
        settings=AppSettings(
            response=ResponseSettings(datetime_utc="+00:00", datetime_precision="ms")
        ),
        include=[layered],
        error_formatter=formatter,
    )
    expected = [
        {
            "inherited_from_error": "2026-01-02T03:04:05.678Z",
            "inner": {
                "from_schema": "2026-01-02T03:04:05.678+00:00",
                "from_field": "2026-01-02T03:04:05.678901Z",
            },
        }
    ]
    async with ASGIClient(app) as client:
        reply = await client.get("/layered")
    assert reply.status == 409
    assert reply.body["details"] == expected
    assert seen == [expected]


async def test_openapi_keeps_date_time_format_unchanged() -> None:
    class StampedOut(Schema, config=SchemaConfig(datetime_utc="Z")):
        created_at: datetime
        expires_at: Annotated[
            datetime, Field(datetime_utc="+00:00", datetime_precision="ms")
        ]

    @http.get("/stamped")
    async def stamped() -> StampedOut:
        return StampedOut(created_at=UTC_WHOLE, expires_at=UTC_MICRO)

    app = Hinoki(include=[stamped], openapi_url="/openapi.json")
    async with ASGIClient(app) as client:
        doc = (await client.get("/openapi.json")).body
    props = doc["components"]["schemas"]["StampedOut"]["properties"]
    assert props["created_at"] == {"type": "string", "format": "date-time"}
    assert props["expires_at"] == {"type": "string", "format": "date-time"}


def test_invalid_datetime_wire_options_are_refused() -> None:
    with pytest.raises(ValueError, match="datetime_utc"):
        SchemaConfig(datetime_utc="z")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="datetime_precision"):
        SchemaConfig(datetime_precision="ns")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="datetime_utc"):
        Field(datetime_utc="utc")  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="datetime_precision"):
        Field(datetime_precision="s")  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="datetime_utc"):

        class BadError(errors.Conflict):
            code = "bad_err"
            datetime_utc = "utc"  # type: ignore[assignment]

    with pytest.raises(RegistrationError, match="datetime_utc"):

        class BadFieldKind(Schema):
            count: Annotated[int, Field(datetime_utc="Z")]


async def test_error_and_subclass_can_override_app_z_back_to_offset() -> None:
    class BaseStamped(Schema, config=SchemaConfig(datetime_utc="Z")):
        created_at: datetime

    class ChildStamped(BaseStamped):
        updated_at: Annotated[datetime, Field(datetime_utc="+00:00")] | None = None

    class DetailOut(Schema):
        at: datetime

    class OffsetError(errors.Conflict):
        code = "offset_error"
        message = "Offset error."
        details_schema = DetailOut
        datetime_utc = "+00:00"

    @http.get("/child")
    async def child() -> ChildStamped:
        return ChildStamped(created_at=UTC_MICRO, updated_at=UTC_MICRO)

    @http.get("/offset-err", errors=(OffsetError,))
    async def offset_err() -> dict[str, str]:
        raise OffsetError(details=DetailOut(at=UTC_MICRO))

    app = Hinoki(
        settings=AppSettings(response=ResponseSettings(datetime_utc="Z")),
        include=[child, offset_err],
    )
    async with ASGIClient(app) as client:
        assert (await client.get("/child")).body == {
            "created_at": "2026-01-02T03:04:05.678901Z",
            "updated_at": "2026-01-02T03:04:05.678901+00:00",
        }
        reply = await client.get("/offset-err")
        assert reply.status == 409
        assert reply.body["details"] == [{"at": "2026-01-02T03:04:05.678901+00:00"}]
