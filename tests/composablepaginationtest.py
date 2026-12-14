"""Composable CRUD lists, ``ItemsPage`` envelope, ``Query[Filters]`` + page
composition, name-conflict diagnostics, and opt-in wire policies across ASGI
and Kiso."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any

import pytest

from hinoki import Caller, Field, Hinoki, Schema, crud, http
from hinoki.auth import Access, BearerAuth
from hinoki.cli.lanesnapshot import decisions_of
from hinoki.db import Database, DatabaseModule
from hinoki.errors import APIError, InputErrors, RegistrationError, ValidationError
from hinoki.filters import Eq, FilterSet, Search
from hinoki.orm import Model, field, use_database
from hinoki.orm.migrations import EMPTY, diff, models_of, render, state_of, statements
from hinoki.pagination import (
    CursorPage,
    CursorPagination,
    CursorParams,
    ItemsPage,
    LimitOffsetPagination,
    OffsetPage,
    OffsetParams,
    Page,
    PageNumberPagination,
    PageParams,
)
from hinoki.resources import from_user, owned_by
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import Coerce
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch

LANES = ["asgi", "kiso"]


@dataclass(frozen=True)
class DomainUser:
    id: str


USERS = {"alice-sub": DomainUser("alice"), "bob-sub": DomainUser("bob")}


class TokenAuth(BearerAuth[Any]):
    async def resolve_token(self, token: str) -> Caller[Any] | None:
        sub = {"alice": "alice-sub", "bob": "bob-sub"}.get(token)
        return None if sub is None else Caller(sub, None)


ACCESS = Access(auth=TokenAuth(), user=lambda c: USERS.get(c.id))


class PagedNote(Model):
    __tablename__ = "composable_notes"
    id: str = field(primary_key=True)
    user_id: str
    title: str
    status: str
    created_at: str


class PagedNoteOut(Schema):
    id: str
    title: str
    status: str
    created_at: str


class NoteFilters(FilterSet):
    status: Eq[str]
    search = Search("title")
    ordering = ("created_at", "title")


class ManualFilters(Schema):
    status: str | None = None
    search: str | None = None


class CollidingOffsetFilters(Schema):
    limit: int | None = None
    status: str | None = None


class CollidingAliasFilters(Schema):
    max_items: Annotated[int | None, Field(alias="page_size")] = None


async def send_get(
    app: Hinoki,
    lane: str,
    target: str,
    *,
    caller_name: str | None = None,
) -> tuple[int, Any]:
    headers: dict[str, str] = {}
    if caller_name is not None:
        headers["authorization"] = f"Bearer {caller_name}"
    if lane == "asgi":
        path, _, query = target.partition("?")
        async with ASGIClient(app) as client:
            reply = await client.get(path, query=query, headers=headers)
        return reply.status, reply.body
    worker = KisoWorker(app, "127.0.0.1", 0, native_dispatch=True)
    port = await worker.start()
    try:
        extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        received = await fetch(port, "GET", target, extra=extra)
    finally:
        await worker.stop()
    body = received.json() if received.body else None
    return received.status, body


async def make_paged_app(tmp_path: Any) -> tuple[Hinoki, Database]:
    url = f"sqlite://{tmp_path / 'paging.sqlite3'}"
    db = await Database.connect(url, max_size=1)
    models = models_of(__name__)
    ops = diff(EMPTY, state_of(models, dialect="sqlite"), dialect="sqlite")
    for stmt in statements(render("init", ops)):
        await db.aexecute(stmt)
    with use_database(db):
        # Tied created_at timestamps on n3/n1/n2 to exercise secondary -id order.
        await PagedNote.acreate(
            id="n3",
            user_id="alice",
            title="Zulu",
            status="open",
            created_at="2026-01-01T10:00:00Z",
        )
        await PagedNote.acreate(
            id="n1",
            user_id="alice",
            title="Alfa",
            status="open",
            created_at="2026-01-01T10:00:00Z",
        )
        await PagedNote.acreate(
            id="n2",
            user_id="alice",
            title="Bravo",
            status="closed",
            created_at="2026-01-01T10:00:00Z",
        )
        await PagedNote.acreate(
            id="n4",
            user_id="bob",
            title="BobOnly",
            status="open",
            created_at="2026-01-01T10:00:00Z",
        )

    notes_crud = crud(
        PagedNote,
        path="/notes",
        read=PagedNoteOut,
        access=ACCESS,
        scope=owned_by(PagedNote, "user_id", key=from_user("id")),
        filters=NoteFilters,
        omit=("retrieve", "create", "update", "delete"),
        pagination=LimitOffsetPagination(
            limit=2,
            max_limit=5,
            cap_limit=True,
            envelope=ItemsPage,
            coerce=Coerce.LAX,
            repeated="last",
            integral_decimal=True,
            on_overflow="clamp",
        ),
    )

    notes_unstable = crud(
        PagedNote,
        path="/notes-unstable",
        name="UnstableNotes",
        read=PagedNoteOut,
        access=ACCESS,
        scope=owned_by(PagedNote, "user_id", key=from_user("id")),
        filters=NoteFilters,
        omit=("retrieve", "create", "update", "delete"),
        pagination=LimitOffsetPagination(
            limit=10,
            max_limit=10,
            stable=False,
            envelope=ItemsPage,
        ),
    )

    @http.get(
        "/manual-offset",
        access=ACCESS,
        pagination=LimitOffsetPagination(
            limit=2,
            max_limit=5,
            cap_limit=True,
            envelope=ItemsPage,
            coerce=Coerce.LAX,
            repeated="last",
            integral_decimal=True,
            on_overflow="clamp",
        ),
    )
    async def manual_offset(
        caller: Caller[DomainUser],
        filters: http.Query[ManualFilters],
        page: OffsetParams,
    ) -> OffsetPage[PagedNoteOut]:
        qs = PagedNote.filter(user_id=caller.user.id)
        if filters.status is not None:
            qs = qs.filter(status=filters.status)
        if filters.search is not None:
            qs = qs.filter(title__icontains=filters.search)
        qs = qs.order_by("created_at")
        return (await qs.apaginate_offset(page)).map(PagedNoteOut.from_model)

    @http.get(
        "/manual-pages",
        access=ACCESS,
        pagination=PageNumberPagination(
            page_size=2,
            max_page_size=5,
            cap_page_size=True,
            envelope=ItemsPage,
            coerce=Coerce.LAX,
            repeated="last",
            integral_decimal=True,
            on_overflow="clamp",
        ),
    )
    async def manual_pages(
        caller: Caller[DomainUser],
        filters: http.Query[ManualFilters],
        page: PageParams,
    ) -> Page[PagedNoteOut]:
        qs = PagedNote.filter(user_id=caller.user.id)
        if filters.status is not None:
            qs = qs.filter(status=filters.status)
        return (await qs.order_by("id").apaginate(page)).map(PagedNoteOut.from_model)

    @http.get(
        "/strict-defaults",
        access=ACCESS,
        pagination=LimitOffsetPagination(limit=2, max_limit=5),
    )
    async def strict_defaults(page: OffsetParams) -> OffsetPage[PagedNoteOut]:
        return (await PagedNote.all().apaginate_offset(page)).map(
            PagedNoteOut.from_model
        )

    app = Hinoki(
        include=[
            notes_crud,
            notes_unstable,
            manual_offset,
            manual_pages,
            strict_defaults,
        ],
        modules=[DatabaseModule(url)],
    )
    return app, db


@pytest.mark.parametrize("lane", LANES)
async def test_composable_crud_list_scope_filters_ordering_and_envelope(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_paged_app(tmp_path)
    try:
        # Alice sees only her 3 rows; tied created_at breaks stably by id.
        status, body = await send_get(
            app,
            lane,
            "/notes?ordering=created_at&limit=10",
            caller_name="alice",
        )
        assert status == 200
        assert list(body) == ["items", "count"]
        assert body["count"] == 3
        assert [row["id"] for row in body["items"]] == ["n1", "n2", "n3"]

        # Bob only sees his own row.
        status, bob_body = await send_get(app, lane, "/notes", caller_name="bob")
        assert status == 200
        assert bob_body["count"] == 1
        assert [row["id"] for row in bob_body["items"]] == ["n4"]

        # Filter + search + ordering on aligned dataset.
        status, filtered = await send_get(
            app,
            lane,
            "/notes?status=open&ordering=-title",
            caller_name="alice",
        )
        assert status == 200
        assert filtered["count"] == 2
        assert [row["id"] for row in filtered["items"]] == ["n3", "n1"]

        # stable=False on LimitOffsetPagination keeps order without PK tie-break.
        status, unstable = await send_get(
            app,
            lane,
            "/notes-unstable?ordering=created_at",
            caller_name="alice",
        )
        assert status == 200
        assert [row["id"] for row in unstable["items"]] == ["n3", "n1", "n2"]
    finally:
        db.close()


@pytest.mark.parametrize("lane", LANES)
async def test_query_schema_composes_with_page_and_wire_policies(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_paged_app(tmp_path)
    try:
        # Disjoint Query[ManualFilters] + OffsetParams + repeated + integral_decimal.
        status, body = await send_get(
            app,
            lane,
            "/manual-offset?status=open&limit=1&limit=2.0&offset=0.0",
            caller_name="alice",
        )
        assert status == 200
        assert list(body) == ["items", "count"]
        assert body["count"] == 2
        assert [row["id"] for row in body["items"]] == ["n1", "n3"]

        # PageNumberPagination twin with repeated, integral_decimal, and cap.
        status, page_body = await send_get(
            app,
            lane,
            "/manual-pages?status=open&page=1&page=1.0&page_size=50",
            caller_name="alice",
        )
        assert status == 200
        assert page_body["count"] == 2
        assert len(page_body["items"]) == 2

        # Overflow clamp with >1e9, >int64, +int64, and int64.0 returns empty 200 page.
        for huge in (
            "1000000001",
            "9223372036854775808",
            "%2B9223372036854775808",
            "9223372036854775808.0",
        ):
            status, clamped = await send_get(
                app,
                lane,
                f"/manual-offset?offset={huge}",
                caller_name="alice",
            )
            assert status == 200, huge
            assert clamped == {"items": [], "count": 3}

        # Non-integral decimals, scientific notation, bare dots, and negatives fail 422.
        for bad in ("limit=2.5", "limit=2e0", "limit=2.", "limit=.0", "limit=-1.0"):
            status, _ = await send_get(
                app, lane, f"/manual-offset?{bad}", caller_name="alice"
            )
            assert status == 422, bad

        # Repeated key whose last value is invalid still fails 422.
        status, _ = await send_get(
            app, lane, "/manual-offset?limit=2&limit=bad", caller_name="alice"
        )
        assert status == 422

        # Existing strict defaults are preserved.
        for bad in ("limit=1&limit=2", "limit=2.0", "limit=6", "offset=1000000001"):
            status, _ = await send_get(
                app, lane, f"/strict-defaults?{bad}", caller_name="alice"
            )
            assert status == 422, bad
    finally:
        db.close()


async def test_openapi_and_collision_diagnostics(tmp_path: Any) -> None:
    app, db = await make_paged_app(tmp_path)
    try:
        spec = app.openapi()
        crud_op = spec["paths"]["/notes"]["get"]
        crud_schema = crud_op["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["$ref"].rsplit("/", 1)[-1]
        assert list(spec["components"]["schemas"][crud_schema]["properties"]) == [
            "items",
            "count",
        ]

        manual_op = spec["paths"]["/manual-offset"]["get"]
        param_names = [p["name"] for p in manual_op["parameters"]]
        assert {"status", "search", "limit", "offset"} <= set(param_names)
        for p in manual_op["parameters"]:
            if p["name"] in {"limit", "offset"}:
                assert "maximum" not in p["schema"]
    finally:
        db.close()

    @http.get("/bad-offset", pagination=LimitOffsetPagination())
    async def bad_offset(
        filters: http.Query[CollidingOffsetFilters], page: OffsetParams
    ) -> OffsetPage[PagedNoteOut]:
        raise AssertionError

    with pytest.raises(RegistrationError, match=r"CollidingOffsetFilters.*limit"):
        Hinoki(include=[bad_offset])

    @http.get("/bad-alias", pagination=PageNumberPagination())
    async def bad_alias(
        filters: http.Query[CollidingAliasFilters], page: PageParams
    ) -> Page[PagedNoteOut]:
        raise AssertionError

    with pytest.raises(RegistrationError, match=r"CollidingAliasFilters.*page_size"):
        Hinoki(include=[bad_alias])


class CollidingCursorFilters(Schema):
    cursor: str | None = None


class BadQuery(APIError):
    status = 400
    code = "bad_query"
    message = "Invalid query."


def test_lax_and_integral_decimal_edge_cases() -> None:
    lax_offset = LimitOffsetPagination(coerce=Coerce.LAX, integral_decimal=True)
    assert lax_offset.parse({"offset": ["-0"]}).offset == 0
    assert lax_offset.parse({"offset": ["-0.0"]}).offset == 0
    assert lax_offset.parse({"limit": ["0" * 19 + "1"]}).limit == 1

    with pytest.raises(ValidationError) as bad_plus_minus:
        lax_offset.parse({"limit": ["+-1"]})
    assert bad_plus_minus.value.details[0].code == "type"

    with pytest.raises(ValidationError) as neg_zero_page:
        PageNumberPagination(coerce=Coerce.LAX).parse({"page": ["-0"]})
    assert neg_zero_page.value.details[0].code == "ge"


def test_direct_itemspage_dump_and_concrete_envelope_route() -> None:
    note = PagedNoteOut(
        id="n1", title="Alfa", status="open", created_at="2026-01-01T10:00:00Z"
    )
    assert Page([note], 1, 10, 1, ItemsPage).dump() == {
        "items": [note.dump()],
        "count": 1,
    }
    assert OffsetPage([note], 10, 0, 1, ItemsPage).dump() == {
        "items": [note.dump()],
        "count": 1,
    }

    @http.get(
        "/concrete-env",
        pagination=PageNumberPagination(envelope=ItemsPage[PagedNoteOut]),
    )
    async def concrete_env(page: PageParams) -> Page[PagedNoteOut]:
        return Page([note], 1, page.page_size, 1)

    app = Hinoki(include=[concrete_env])
    assert "422" in app.openapi()["paths"]["/concrete-env"]["get"]["responses"]


@pytest.mark.parametrize("lane", LANES)
async def test_forbid_extra_query_and_cursor_composition(
    tmp_path: Any, lane: str
) -> None:
    app, db = await make_paged_app(tmp_path)
    try:
        # Unknown query key still triggers extra_forbidden after stripping page keys.
        status, body = await send_get(
            app,
            lane,
            "/manual-offset?status=open&limit=2&extra=1",
            caller_name="alice",
        )
        assert status == 422
        assert body["details"][0]["code"] == "extra_forbidden"
    finally:
        db.close()

    secret = "s" * 32

    @http.get(
        "/cursor-filtered",
        pagination=CursorPagination(page_size=2, max_page_size=5, secret=secret),
        input_errors=InputErrors(query=BadQuery),
    )
    async def cursor_filtered(
        filters: http.Query[ManualFilters], page: CursorParams
    ) -> CursorPage[PagedNoteOut]:
        return CursorPage([], None, None, page.limit)

    cursor_app = Hinoki(include=[cursor_filtered])
    status, ok_body = await send_get(
        cursor_app, lane, "/cursor-filtered?status=open&limit=2"
    )
    assert (status, ok_body["page_size"]) == (200, 2)

    status, err_body = await send_get(cursor_app, lane, "/cursor-filtered?limit=abc")
    assert (status, err_body["error"]) == (400, "bad_query")

    @http.get("/bad-cursor", pagination=CursorPagination(secret=secret))
    async def bad_cursor(
        filters: http.Query[CollidingCursorFilters], page: CursorParams
    ) -> CursorPage[PagedNoteOut]:
        raise AssertionError

    with pytest.raises(RegistrationError, match=r"CollidingCursorFilters.*cursor"):
        Hinoki(include=[bad_cursor])


def test_crud_plan_eligibility_for_custom_page_policies(tmp_path: Any) -> None:
    db_url = f"sqlite://{tmp_path / 'plan.sqlite3'}"
    for pag in (
        PageNumberPagination(stable=False),
        PageNumberPagination(repeated="last"),
        PageNumberPagination(integral_decimal=True),
        PageNumberPagination(coerce=Coerce.LAX),
    ):
        res = crud(
            PagedNote,
            path="/items",
            read=PagedNoteOut,
            omit=("create", "update", "delete"),
            public_writes=True,
            pagination=pag,
        )
        app = Hinoki(include=[res], modules=[DatabaseModule(db_url)])
        decisions = decisions_of(app)
        list_route = next(r for r in app.routes if r.path == "/items")
        get_route = next(r for r in app.routes if r.path == "/items/{item_id}")
        assert decisions[id(list_route)].mode != "crud"
        if pag.stable:
            assert decisions[id(get_route)].mode == "crud"
