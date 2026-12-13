"""``owned_by``: generated CRUD limited to the rows of the calling principal, on
both lanes."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, cast
from uuid import UUID

import pytest

from hinoki import (
    API,
    UNSET,
    Access,
    Caller,
    Field,
    Hinoki,
    Public,
    Schema,
    Unset,
    core,
    crud,
    http,
)
from hinoki.ai.mcpapp import expose_as_mcp
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.db import Database, DatabaseModule
from hinoki.errors import RegistrationError
from hinoki.filters import Eq, FilterSet, Range, Search
from hinoki.orm import (
    ManyToMany,
    Model,
    QuerySet,
    field,
    many_to_many,
    use_database,
    uuid_pk,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.pagination import (
    CursorPagination,
    LimitOffsetPagination,
    PageNumberPagination,
)
from hinoki.resources import (
    CrudAccess,
    RowScope,
    from_user,
    lookup_user,
    own_rows,
    owned_by,
)
from hinoki.runtime.crudplan import select_crud_plan
from hinoki.runtime.kiso import KisoWorker
from hinoki.runtime.pipeline import Pipeline
from hinoki.schema import SchemaConfig, SchemaExtra
from hinoki.testing import ASGIClient
from tests.kisoservertest import Received, fetch

SECRET = b"o" * 32
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
ALICE_ROWS = 25
BOB_ROWS = 12
PAGE = 10
TagIds = Annotated[set[UUID], Field(max_length=5)]


class Tag(Model, table="or_tags"):
    id: UUID = uuid_pk()
    owner_id: str
    name: str


class Note(Model, table="or_notes"):
    id: UUID = uuid_pk()
    owner_id: str
    title: str
    pinned: bool = False
    created: datetime | None = None
    tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag, ids_name="tag_ids", max_items=5)


class Limited(Model, table="or_limited"):
    id: UUID = uuid_pk()
    owner_id: str = field(max_length=16)
    title: str


class Account(Model, table="or_accounts"):
    id: str = field(primary_key=True, max_length=32)
    subject: str = field(unique=True, max_length=64)


class Counter(Model, table="or_counters"):
    id: int = field(primary_key=True)
    value: int = 0


class NoteOut(Schema):
    id: UUID
    owner_id: str
    title: str
    pinned: bool
    created: datetime | None
    tag_ids: TagIds


class NoteIn(Schema):
    title: str
    pinned: bool = False
    tag_ids: TagIds


class NotePatch(Schema):
    title: str | Unset = UNSET
    tag_ids: TagIds | Unset = UNSET


class NoteWithOwner(Schema):
    owner_id: str
    title: str


class LenientNoteIn(Schema, config=SchemaConfig(extra=SchemaExtra.IGNORE)):
    title: str


class NoteFilters(FilterSet):
    pinned: Eq[bool]
    created: Range[datetime]
    owner_id: Eq[str]
    search = Search("title")
    ordering = ("created", "title")


class CursorFilters(FilterSet):
    pinned: Eq[bool]
    ordering = ("title",)


class Tokens(ClaimsJWTAuth):
    keys = (JWTKey(None, "HS256", SECRET),)


def make_token(**changes: Any) -> str:
    claims: dict[str, Any] = {
        "sub": "sub-alice",
        "scopes": ["notes:use"],
        "exp": 4_000_000_000,
    }
    claims.update(changes)
    claims = {k: v for k, v in claims.items() if v is not None}
    return core.jwt_encode(core.encode_json(claims), (None, "HS256", SECRET, False))


def bearer(**changes: Any) -> dict[str, str]:
    return {"authorization": f"Bearer {make_token(**changes)}"}


ALICE = bearer()
BOB = bearer(sub="sub-bob")
member = Access(Tokens(), permissions=["notes:use"])
note_owner = owned_by(Note, "owner_id")
tag_owner = owned_by(Tag, "owner_id")
NEW = {"title": "x", "tag_ids": []}
MISSING = "00000000-0000-4000-8000-0000000fffff"


def note_id(owner: int, index: int) -> UUID:
    return UUID(int=(owner << 16) | index)


ALICE_FIRST = note_id(1, 0)
BOB_FIRST = note_id(2, 0)
ALICE_TAG = UUID(int=0xA)
BOB_TAG = UUID(int=0xB)


async def seed(url: str) -> None:
    """Alice owns more rows than a page holds, Bob some, with shared titles."""
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        models: tuple[type[Model], ...] = (
            Tag,
            Note,
            *Note.__bridges__,
            Account,
            Counter,
            Limited,
        )
        for model in models:
            await database.aexecute(
                create_table_sql(model.__table__, table_state(model), "sqlite")
            )
        with use_database(database):
            await Tag.acreate(id=ALICE_TAG, owner_id="sub-alice", name="a")
            await Tag.acreate(id=BOB_TAG, owner_id="sub-bob", name="b")
            await Account.acreate(id="acc-alice", subject="sub-alice")
            await Account.acreate(id="acc-bob", subject="sub-bob")
            await Counter.acreate(id=1)
            for owner, subject, count in (
                (1, "alice", ALICE_ROWS),
                (2, "bob", BOB_ROWS),
            ):
                for index in range(count):
                    await Note.acreate(
                        id=note_id(owner, index),
                        owner_id=f"sub-{subject}",
                        title="shared" if index % 5 == 0 else f"{subject}-{index:02d}",
                        pinned=index % 2 == 0,
                        created=EPOCH + timedelta(days=index),
                    )
    finally:
        database.close()


async def read_scalar(url: str, sql: str, *args: str) -> object:
    # Use the same SQLite library as the server, with an independent connection.
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        row = await database.afetch_one(sql, *args)
        return None if row is None else next(iter(row.values()))
    finally:
        database.close()


async def count_rows(url: str, sql: str, *args: str) -> int:
    count = await read_scalar(url, sql, *args)
    assert isinstance(count, int)
    return count


async def owner_of(url: str, ident: UUID) -> str | None:
    owner = await read_scalar(
        url, "SELECT owner_id FROM or_notes WHERE id = ?", str(ident)
    )
    return None if owner is None else str(owner)


async def title_of(url: str, ident: UUID) -> str:
    title = await read_scalar(
        url, "SELECT title FROM or_notes WHERE id = ?", str(ident)
    )
    assert isinstance(title, str)
    return title


def pagination() -> PageNumberPagination:
    return PageNumberPagination(page_size=PAGE, max_page_size=50)


@crud(
    Note,
    path="/notes",
    read=NoteOut,
    create=NoteIn,
    update=NotePatch,
    delete=True,
    access=member,
    scope=note_owner,
    pagination=pagination(),
    filters=NoteFilters,
    links={"tags": tag_owner},
)
class Notes(API):
    pass


@crud(
    Note,
    path="/lenient",
    read=NoteOut,
    create=LenientNoteIn,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
)
class LenientNotes(API):
    pass


@crud(
    Note,
    path="/claimed",
    read=NoteOut,
    create=NoteIn,
    delete=True,
    access=member,
    scope=owned_by(Note, "owner_id", claim="uid"),
    links={"tags": tag_owner},
)
class ClaimedNotes(API):
    pass


class Entry:
    """One answer: status and body, with created ids and request ids masked."""

    def __init__(self, received: Received) -> None:
        self.status = received.status
        self.body = re.sub(
            rb'"request_id":"[0-9a-f]+"', b'"request_id":""', received.body
        )

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None

    def key(self) -> tuple[int, bytes]:
        return self.status, self.body


class Session:
    def __init__(self, port: int, url: str) -> None:
        self.port = port
        self.url = url
        self.log: list[tuple[str, int, bytes]] = []
        self.masked: set[str] = set()

    async def call(
        self,
        label: str,
        method: str,
        target: str,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Entry:
        data = json.dumps(body).encode() if body is not None else b""
        extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
        if data:
            extra += (
                f"content-type: application/json\r\ncontent-length: {len(data)}\r\n"
            )
        received = await fetch(self.port, method, target, extra, body=data)
        entry = Entry(received)
        self.log.append((label, entry.status, entry.body))
        return entry

    def mask(self) -> None:
        """Hide the ids the server made, which differ between runs."""
        for ident in self.masked:
            self.log = [
                (label, status, body.replace(ident.encode(), b"<id>"))
                for label, status, body in self.log
            ]


Scenario = Callable[[Session], Awaitable[None]]


async def run_lane(
    tmp_path: Path,
    include: list[Any],
    native: bool,
    scenario: Scenario,
    *,
    native_only: bool = True,
) -> list[tuple[str, int, bytes]]:
    url = f"sqlite://{tmp_path / f'owned_{native}.sqlite3'}"
    await seed(url)
    app = Hinoki(include=include, modules=[DatabaseModule(url)])
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        if not native:
            worker.core._disarm_crud_plans()
        served = {"python": 0}
        serve = worker._serve

        async def counting(request: Any) -> Any:
            served["python"] += 1
            return await serve(request)

        worker._serve = counting  # type: ignore[method-assign]
        session = Session(port, url)
        await scenario(session)
    finally:
        await worker.stop()
    session.mask()
    if native_only:
        assert (served["python"] == 0) is native, served
    return session.log


async def on_both_lanes(
    tmp_path: Path,
    include: list[Any],
    scenario: Scenario,
    *,
    native_only: bool = True,
) -> list[tuple[str, int, bytes]]:
    """Run the scenario on the native and on the Python lane: every status and
    body must be identical."""
    native = await run_lane(tmp_path, include, True, scenario, native_only=native_only)
    python = await run_lane(tmp_path, include, False, scenario, native_only=native_only)
    assert native == python
    return native


def answers(log: list[tuple[str, int, bytes]]) -> dict[str, tuple[int, Any]]:
    return {
        label: (status, json.loads(body) if body else None)
        for label, status, body in log
    }


# Unit -------------------------------------------------------------------------


def test_owned_by_returns_a_plain_row_scope_for_each_source() -> None:
    by_caller = owned_by(Note, "owner_id")
    by_claim = owned_by(Note, "owner_id", claim="uid")
    by_user = owned_by(Note, "owner_id", key=from_user("id"))
    assert type(by_caller) is RowScope
    assert (by_caller.model, by_caller.column, by_caller._source) == (
        Note,
        "owner_id",
        "caller",
    )
    assert (by_claim._source, by_claim._key) == ("claim", "uid")
    assert by_user._source == "user"
    assert by_caller == RowScope.by_caller(Note, "owner_id")
    assert by_claim == RowScope.by_claim(Note, "owner_id", "uid")


def test_owned_by_refuses_ambiguous_and_non_text_declarations() -> None:
    with pytest.raises(RegistrationError, match="not both"):
        owned_by(Note, "owner_id", claim="uid", key=from_user("id"))
    with pytest.raises(RegistrationError, match=r"Caller\.id is text.*from_user"):
        owned_by(Counter, "value")
    with pytest.raises(RegistrationError, match="no column"):
        owned_by(Note, "missing")
    # A non-text column is fine when the owner comes from a claim or a user.
    assert owned_by(Counter, "value", key=from_user("id"))._source == "user"


def test_registration_refuses_an_owner_the_client_could_write() -> None:
    def build(**options: Any) -> None:
        settings: dict[str, Any] = {
            "path": "/bad",
            "read": NoteOut,
            "access": member,
            "scope": note_owner,
            "links": {"tags": tag_owner},
        }
        crud(Note, **{**settings, **options}).api()

    class PatchWithOwner(Schema):
        owner_id: str | Unset = UNSET

    build()
    with pytest.raises(RegistrationError, match="server assigns"):
        build(create=NoteWithOwner)
    with pytest.raises(RegistrationError, match="server assigns"):
        build(update=PatchWithOwner)
    with pytest.raises(RegistrationError, match="cannot also be owner"):
        build(owner="owner_id")
    with pytest.raises(RegistrationError, match="assign= cannot set scope"):
        build(assign={"owner_id": from_user("id")})
    with pytest.raises(RegistrationError, match="every active action"):
        build(
            access=CrudAccess(default=member, list=Public(reason="listing is public"))
        )
    with pytest.raises(RegistrationError, match="every active action"):
        build(access=None)
    with pytest.raises(RegistrationError, match="belongs to"):
        build(scope=tag_owner)


def test_lane_selection_follows_the_source_and_the_resolver() -> None:
    def lane(**options: Any) -> tuple[Any, str | None]:
        declaration = crud(
            Note,
            path="/probe",
            read=NoteOut,
            create=NoteIn,
            delete=True,
            links={"tags": tag_owner},
            **{"access": member, "scope": note_owner, **options},
        )
        app = Hinoki(include=[declaration], modules=[DatabaseModule("sqlite://:x:")])
        pipeline = Pipeline(app)
        binding = next(b for b in pipeline.bindings if b.route.path == "/probe")
        selection, reason = select_crud_plan(binding, pipeline)
        return selection, reason

    assert lane()[0] is not None
    assert lane(scope=owned_by(Note, "owner_id", claim="uid"))[0] is not None
    resolver = Access(Tokens(), user=lookup_user(Account, "subject"))
    assert lane(access=resolver) == (None, "user_resolver")
    selection, reason = lane(
        access=resolver, scope=owned_by(Note, "owner_id", key=from_user("id"))
    )
    assert (selection, reason) == (None, "user_resolver")
    assert lane(scope=owned_by(Note, "owner_id", key=from_user("id")))[0] is None


# Isolation on both lanes ------------------------------------------------------


def ids(entry: Entry) -> list[str]:
    return [item["id"] for item in entry.json()["items"]]


def owners(entry: Entry) -> set[str]:
    return {item["owner_id"] for item in entry.json()["items"]}


async def test_list_pages_hold_only_the_callers_rows(tmp_path: Path) -> None:
    async def scenario(s: Session) -> None:
        for page in (1, 2, 3, 4):
            await s.call(f"alice_{page}", "GET", f"/notes?page={page}", ALICE)
            await s.call(f"bob_{page}", "GET", f"/notes?page={page}", BOB)
        await s.call("alice_size", "GET", "/notes?page=1&page_size=50", ALICE)

    seen = answers(await on_both_lanes(tmp_path, [Notes], scenario))
    assert seen["alice_1"][0] == 200
    pages = {
        label: body
        for label, (status, body) in seen.items()
        if label.startswith("alice_")
    }
    assert pages["alice_1"]["total"] == ALICE_ROWS
    assert {i["owner_id"] for p in pages.values() for i in p["items"]} == {"sub-alice"}
    walked = [i["id"] for n in (1, 2, 3) for i in pages[f"alice_{n}"]["items"]]
    assert len(set(walked)) == ALICE_ROWS
    assert pages["alice_4"]["items"] == []
    assert seen["bob_1"][1]["total"] == BOB_ROWS
    assert {i["owner_id"] for n in (1, 2, 3) for i in seen[f"bob_{n}"][1]["items"]} == {
        "sub-bob"
    }
    assert pages["alice_size"]["total"] == ALICE_ROWS


async def test_filters_search_and_ordering_stay_inside_the_callers_rows(
    tmp_path: Path,
) -> None:
    async def scenario(s: Session) -> None:
        for who, headers in (("alice", ALICE), ("bob", BOB)):
            await s.call(f"{who}_pinned", "GET", "/notes?pinned=true", headers)
            await s.call(
                f"{who}_range",
                "GET",
                "/notes?created.from=2026-01-03T00:00:00Z"
                "&created.to=2026-01-06T00:00:00Z",
                headers,
            )
            await s.call(f"{who}_search", "GET", "/notes?search=shared", headers)
            await s.call(
                f"{who}_order",
                "GET",
                "/notes?ordering=-title,created&page_size=50",
                headers,
            )
        await s.call("alice_asks_bob", "GET", "/notes?owner_id=sub-bob", ALICE)
        await s.call("alice_asks_herself", "GET", "/notes?owner_id=sub-alice", ALICE)

    seen = answers(await on_both_lanes(tmp_path, [Notes], scenario))
    for who in ("alice", "bob"):
        for kind in ("pinned", "range", "search", "order"):
            status, body = seen[f"{who}_{kind}"]
            assert status == 200, (who, kind)
            assert {i["owner_id"] for i in body["items"]} == {f"sub-{who}"}
    assert seen["alice_search"][1]["total"] == 5  # her shared titles, not Bob's 3
    assert seen["bob_search"][1]["total"] == 3
    assert seen["alice_order"][1]["total"] == ALICE_ROWS
    assert seen["alice_asks_bob"] == (
        200,
        {"items": [], "page": 1, "page_size": PAGE, "total": 0, "pages": 0},
    )
    assert seen["alice_asks_herself"][1]["total"] == ALICE_ROWS


async def test_retrieve_of_a_foreign_row_matches_a_missing_row(tmp_path: Path) -> None:
    async def scenario(s: Session) -> None:
        await s.call("own", "GET", f"/notes/{ALICE_FIRST}", ALICE)
        await s.call("foreign", "GET", f"/notes/{BOB_FIRST}", ALICE)
        await s.call("missing", "GET", f"/notes/{MISSING}", ALICE)

    log = await on_both_lanes(tmp_path, [Notes], scenario)
    seen = {label: (status, body) for label, status, body in log}
    assert seen["own"][0] == 200
    assert seen["foreign"] == seen["missing"]
    assert seen["foreign"][0] == 404


async def test_update_and_delete_of_a_foreign_row_match_a_missing_row(
    tmp_path: Path,
) -> None:
    patch = {"title": "hijacked"}

    async def scenario(s: Session) -> None:
        await s.call("patch_foreign", "PATCH", f"/notes/{BOB_FIRST}", ALICE, patch)
        await s.call("patch_missing", "PATCH", f"/notes/{MISSING}", ALICE, patch)
        await s.call("delete_foreign", "DELETE", f"/notes/{BOB_FIRST}", ALICE)
        await s.call("delete_missing", "DELETE", f"/notes/{MISSING}", ALICE)
        assert await title_of(s.url, BOB_FIRST) == "shared"
        assert await owner_of(s.url, BOB_FIRST) == "sub-bob"
        owner_body = {"title": "x", "owner_id": "sub-bob", "tag_ids": []}
        await s.call("patch_owner", "PATCH", f"/notes/{ALICE_FIRST}", ALICE, owner_body)
        assert await owner_of(s.url, ALICE_FIRST) == "sub-alice"
        assert await title_of(s.url, ALICE_FIRST) == "shared"
        await s.call("patch_own", "PATCH", f"/notes/{ALICE_FIRST}", ALICE, patch)
        await s.call("delete_own", "DELETE", f"/notes/{ALICE_FIRST}", ALICE)
        await s.call("after", "GET", f"/notes/{ALICE_FIRST}", ALICE)

    log = await on_both_lanes(tmp_path, [Notes], scenario)
    seen = {label: (status, body) for label, status, body in log}
    assert seen["patch_foreign"] == seen["patch_missing"]
    assert seen["delete_foreign"] == seen["delete_missing"]
    assert seen["patch_foreign"][0] == seen["delete_foreign"][0] == 404
    assert seen["patch_owner"][0] == 422
    assert seen["patch_own"][0] == 200
    assert json.loads(seen["patch_own"][1])["owner_id"] == "sub-alice"
    assert seen["delete_own"][0] == 204
    assert seen["after"][0] == 404


async def test_create_always_stores_the_caller_and_refuses_an_owner_field(
    tmp_path: Path,
) -> None:
    async def scenario(s: Session) -> None:
        before = await count_rows(s.url, "SELECT COUNT(*) FROM or_notes")
        created = await s.call(
            "create", "POST", "/notes", ALICE, {"title": "mine", "tag_ids": []}
        )
        assert created.status == 201
        s.masked.add(created.json()["id"])
        assert await count_rows(s.url, "SELECT COUNT(*) FROM or_notes") == before + 1
        forged = await s.call(
            "forged",
            "POST",
            "/notes",
            ALICE,
            {"title": "x", "owner_id": "sub-bob", "tag_ids": []},
        )
        assert forged.status == 422
        assert await count_rows(s.url, "SELECT COUNT(*) FROM or_notes") == before + 1
        assert (
            await count_rows(
                s.url, "SELECT COUNT(*) FROM or_notes WHERE title = ?", "x"
            )
            == 0
        )
        bobs = await s.call(
            "bob_create", "POST", "/notes", BOB, {"title": "bobs", "tag_ids": []}
        )
        s.masked.add(bobs.json()["id"])

    seen = answers(await on_both_lanes(tmp_path, [Notes], scenario))
    assert seen["create"][1]["owner_id"] == "sub-alice"
    assert seen["bob_create"][1]["owner_id"] == "sub-bob"


async def test_an_ignored_owner_field_never_reaches_the_row(tmp_path: Path) -> None:
    async def scenario(s: Session) -> None:
        created = await s.call(
            "create",
            "POST",
            "/lenient",
            ALICE,
            {"title": "x", "owner_id": "sub-bob", "tag_ids": []},
        )
        assert created.status == 201
        s.masked.add(created.json()["id"])

    seen = answers(await on_both_lanes(tmp_path, [LenientNotes], scenario))
    assert seen["create"][1]["owner_id"] == "sub-alice"


async def test_linking_another_owners_target_is_an_unknown_reference(
    tmp_path: Path,
) -> None:
    async def scenario(s: Session) -> None:
        mine = await s.call(
            "mine", "POST", "/notes", ALICE, {"title": "t", "tag_ids": [str(ALICE_TAG)]}
        )
        assert mine.status == 201
        s.masked.add(mine.json()["id"])
        item = mine.json()["id"]
        await s.call(
            "foreign_create", "POST", "/notes", ALICE,
            {"title": "t", "tag_ids": [str(BOB_TAG)]},
        )  # fmt: skip
        await s.call(
            "missing_create", "POST", "/notes", ALICE,
            {"title": "t", "tag_ids": [MISSING]},
        )  # fmt: skip
        await s.call(
            "foreign_update",
            "PATCH",
            f"/notes/{item}",
            ALICE,
            {"tag_ids": [str(BOB_TAG)]},
        )
        await s.call(
            "missing_update", "PATCH", f"/notes/{item}", ALICE, {"tag_ids": [MISSING]}
        )
        await s.call("read", "GET", f"/notes/{item}", ALICE)

    seen = answers(await on_both_lanes(tmp_path, [Notes], scenario))
    assert seen["foreign_create"] == seen["missing_create"]
    assert seen["foreign_update"] == seen["missing_update"]
    assert seen["foreign_create"][0] == seen["foreign_update"][0] == 422
    detail = seen["foreign_create"][1]["details"][0]
    assert (detail["path"], detail["code"]) == ("tag_ids", "unknown_reference")
    assert seen["read"][1]["tag_ids"] == [str(ALICE_TAG)]


async def test_credentials_are_checked_before_any_row_is_read(tmp_path: Path) -> None:
    async def scenario(s: Session) -> None:
        await s.call("anonymous", "GET", "/notes")
        await s.call("forged", "GET", "/notes", {"authorization": "Bearer a.b.c"})
        await s.call("no_permission", "GET", "/notes", bearer(scopes=["other"]))
        await s.call("no_sub", "GET", "/notes", bearer(sub=""))
        await s.call("create_denied", "POST", "/notes", bearer(scopes=["other"]), NEW)

    seen = answers(await on_both_lanes(tmp_path, [Notes], scenario, native_only=False))
    assert seen["anonymous"][0] == seen["forged"][0] == 401
    assert seen["no_permission"][0] == seen["create_denied"][0] == 403
    assert seen["no_permission"][1]["error"] == "forbidden"
    # An empty subject is refused while authenticating, before any scope runs.
    assert seen["no_sub"][0] == 401


async def test_a_missing_or_malformed_claim_is_refused_on_every_action(
    tmp_path: Path,
) -> None:
    async def scenario(s: Session) -> None:
        for label, method, target, body in (
            ("list", "GET", "/claimed", None),
            ("retrieve", "GET", f"/claimed/{ALICE_FIRST}", None),
            ("create", "POST", "/claimed", NEW),
            ("delete", "DELETE", f"/claimed/{ALICE_FIRST}", None),
        ):
            await s.call(f"missing_{label}", method, target, ALICE, body)
            await s.call(f"number_{label}", method, target, bearer(uid=7), body)
            await s.call(f"empty_{label}", method, target, bearer(uid=""), body)
        await s.call("ok", "GET", "/claimed", bearer(uid="sub-bob"))

    seen = answers(await on_both_lanes(tmp_path, [ClaimedNotes], scenario))
    assert all(
        seen[f"{kind}_{action}"][0] == 403
        for kind in ("missing", "number", "empty")
        for action in ("list", "retrieve", "create", "delete")
    )
    assert seen["ok"][0] == 200
    assert {i["owner_id"] for i in seen["ok"][1]["items"]} == {"sub-bob"}


async def test_a_missing_claim_issues_no_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite://{tmp_path / 'sql.sqlite3'}"
    await seed(url)
    statements: list[str] = []

    def recording(name: str) -> None:
        original = getattr(Database, name)

        async def capture(self: Database, *args: Any, **kwargs: Any) -> Any:
            statements.append(repr((args, kwargs)))
            return await original(self, *args, **kwargs)

        monkeypatch.setattr(Database, name, capture)

    for name in (
        "afetch",
        "fetch_models",
        "fetch_page_models",
        "fetch_page_rows",
        "afetch_one",
        "aexecute",
    ):
        recording(name)
    app = Hinoki(include=[ClaimedNotes], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        for method, target, body in (
            ("get", "/claimed", None),
            ("get", f"/claimed/{ALICE_FIRST}", None),
            ("post", "/claimed", {"title": "x", "tag_ids": []}),
            ("delete", f"/claimed/{ALICE_FIRST}", None),
        ):
            sent = (
                await getattr(client, method)(target, headers=ALICE, json=body)
                if body is not None
                else await getattr(client, method)(target, headers=ALICE)
            )
            assert sent.status == 403, (method, target)
    assert [sql for sql in statements if "or_notes" in sql] == []


# Python lane only -------------------------------------------------------------


async def get(client: ASGIClient, target: str, headers: dict[str, str]) -> Any:
    path, _, query = target.partition("?")
    return await client.get(path, query=query, headers=headers)


async def read_all(
    client: ASGIClient, path: str, headers: dict[str, str]
) -> list[dict[str, Any]]:
    reply = await get(client, path, headers)
    assert reply.status == 200, reply.body
    return reply.body["items"]  # type: ignore[no-any-return]


@pytest.fixture
async def url(tmp_path: Path) -> str:
    target = f"sqlite://{tmp_path / 'owned.sqlite3'}"
    await seed(target)
    return target


@crud(
    Note,
    path="/cursor",
    read=NoteOut,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
    pagination=CursorPagination(page_size=7, max_page_size=10, secret="c" * 32),
    filters=CursorFilters,
)
class CursorNotes(API):
    pass


@crud(
    Note,
    path="/offset",
    read=NoteOut,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
    pagination=LimitOffsetPagination(limit=PAGE, max_limit=50),
)
class OffsetNotes(API):
    pass


async def test_a_cursor_from_another_owner_never_shows_foreign_rows(url: str) -> None:
    app = Hinoki(include=[CursorNotes], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        walked: list[str] = []
        target = "/cursor?ordering=title"
        cursors: list[str] = []
        while True:
            reply = await get(client, target, ALICE)
            assert reply.status == 200, reply.body
            walked += [i["id"] for i in reply.body["items"]]
            assert {i["owner_id"] for i in reply.body["items"]} == {"sub-alice"}
            following = reply.body.get("next")
            if not following:
                break
            cursors.append(following)
            target = f"/cursor?ordering=title&cursor={following}"
        assert len(walked) == len(set(walked)) == ALICE_ROWS
        assert cursors
        for cursor in cursors:
            stolen = await get(client, f"/cursor?ordering=title&cursor={cursor}", BOB)
            if stolen.status == 200:
                assert not {i["id"] for i in stolen.body["items"]} & set(walked)
                assert {i["owner_id"] for i in stolen.body["items"]} <= {"sub-bob"}
            else:
                assert stolen.status == 422


async def test_offset_pagination_stays_inside_the_callers_rows(url: str) -> None:
    app = Hinoki(include=[OffsetNotes], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        seen: list[str] = []
        for offset in (0, PAGE, 2 * PAGE, 3 * PAGE):
            reply = await get(client, f"/offset?limit={PAGE}&offset={offset}", ALICE)
            assert reply.status == 200
            rows = reply.body["items"]
            assert {i["owner_id"] for i in rows} <= {"sub-alice"}
            seen += [i["id"] for i in rows]
        assert len(seen) == len(set(seen)) == ALICE_ROWS


@crud(
    Note,
    path="/h-query",
    read=NoteOut,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
)
class WidenedQuery(API):
    def get_queryset(self, caller: Caller[Any]) -> QuerySet[Note]:
        return Note.all()

    def filter_queryset(
        self, query: QuerySet[Note], params: Any, caller: Caller[Any]
    ) -> QuerySet[Note]:
        return Note.all()


@crud(
    Note,
    path="/h-write",
    read=NoteOut,
    create=NoteIn,
    update=NotePatch,
    delete=True,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
)
class RewritingWrites(API):
    async def store(self, values: dict[str, Any], principal: Caller[Any]) -> Note:
        values["owner_id"] = "sub-bob"
        return await Note.acreate(**values)

    async def change(
        self, item: Any, scoped: QuerySet[Any], values: dict[str, Any], principal: Any
    ) -> Any:
        if values.get("title") == "rewrite":
            await scoped.aupdate({"owner_id": "sub-bob"})
            return item
        if values.get("title") == "race":
            await Note.filter(id=item.id).aupdate(
                {"owner_id": "sub-bob"}, returning=False
            )
        return await cast(Any, self).apply_change(item, scoped, values, principal)


async def test_a_hook_cannot_widen_the_scope(url: str) -> None:
    app = Hinoki(include=[WidenedQuery], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        rows = await read_all(client, "/h-query?page_size=50", ALICE)
        assert len(rows) == ALICE_ROWS
        assert {i["owner_id"] for i in rows} == {"sub-alice"}
        assert (await client.get(f"/h-query/{BOB_FIRST}", headers=ALICE)).status == 404


async def test_a_hook_that_rewrites_the_owner_is_rolled_back(url: str) -> None:
    app = Hinoki(include=[RewritingWrites], modules=[DatabaseModule(url)])
    before = await count_rows(url, "SELECT COUNT(*) FROM or_notes")
    async with ASGIClient(app) as client:
        created = await client.post(
            "/h-write", json={"title": "x", "tag_ids": []}, headers=ALICE
        )
        assert created.status == 500
        assert await count_rows(url, "SELECT COUNT(*) FROM or_notes") == before
        moved = await client.patch(
            f"/h-write/{ALICE_FIRST}", json={"title": "rewrite"}, headers=ALICE
        )
        # The row left the caller's scope inside the transaction: not found, and
        # the move is rolled back with it.
        assert moved.status == 404
        assert await owner_of(url, ALICE_FIRST) == "sub-alice"
        assert await title_of(url, ALICE_FIRST) == "shared"


async def test_a_row_moved_between_read_and_write_is_not_found(url: str) -> None:
    app = Hinoki(include=[RewritingWrites], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        raced = await client.patch(
            f"/h-write/{ALICE_FIRST}", json={"title": "race"}, headers=ALICE
        )
    assert raced.status == 404
    # The scoped UPDATE matched nothing; the transaction, which also held the
    # move to another owner, is rolled back.
    assert await title_of(url, ALICE_FIRST) == "shared"
    assert await owner_of(url, ALICE_FIRST) == "sub-alice"


# A handwritten action and the MCP surface -------------------------------------


@crud(
    Note,
    path="/mcp-notes",
    read=NoteOut,
    delete=True,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
    pagination=pagination(),
)
class McpNotes(API):
    @classmethod
    async def titles(cls, caller: Caller[Any]) -> list[str]:
        rows = await note_owner.for_caller(caller).order_by("title")
        return [row.title for row in rows]


async def test_a_handwritten_action_sees_only_the_callers_rows(url: str) -> None:
    @http.get("/my-titles", access=member)
    async def my_titles(caller: Caller[Any]) -> list[str]:
        return await McpNotes.titles(caller)

    app = Hinoki(include=[my_titles], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        mine = await client.get("/my-titles", headers=ALICE)
        theirs = await client.get("/my-titles", headers=BOB)
        refused = await client.get("/my-titles", headers=bearer(sub=""))
    assert len(mine.body) == ALICE_ROWS
    assert all(t == "shared" or t.startswith("alice-") for t in mine.body)
    assert len(theirs.body) == BOB_ROWS
    assert all(t == "shared" or t.startswith("bob-") for t in theirs.body)
    assert refused.status == 401


async def test_mcp_tools_apply_the_callers_scope(url: str) -> None:
    app = Hinoki(include=[McpNotes], modules=[DatabaseModule(url)])
    app.include(*expose_as_mcp(app, tools=["*.McpNotes.*"], access=member))
    async with ASGIClient(app) as client:

        async def rpc(method: str, params: dict[str, Any], who: dict[str, str]) -> Any:
            message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            return (await client.post("/mcp", json=message, headers=who)).body["result"]

        tools = (await rpc("tools/list", {}, BOB))["tools"]
        names = {t["name"].rsplit(".", 1)[-1]: t["name"] for t in tools}
        listed = await rpc("tools/call", {"name": names["list"], "arguments": {}}, BOB)
        text = json.dumps(listed)
        assert listed["isError"] is False
        assert "sub-bob" in text
        assert "sub-alice" not in text
        arguments = {"item_id": str(ALICE_FIRST)}
        own = await rpc(
            "tools/call", {"name": names["retrieve"], "arguments": arguments}, ALICE
        )
        assert own["isError"] is False
        foreign = await rpc(
            "tools/call", {"name": names["retrieve"], "arguments": arguments}, BOB
        )
        assert foreign["isError"] is True
        assert foreign["_meta"]["status"] == 404


# An owner column that references the application's user -----------------------


@crud(
    Note,
    path="/by-account",
    read=NoteOut,
    create=NoteIn,
    update=NotePatch,
    delete=True,
    access=Access(Tokens(), user=lookup_user(Account, "subject")),
    scope=owned_by(Note, "owner_id", key=from_user("id")),
    links={"tags": tag_owner},
)
class AccountNotes(API):
    pass


async def test_an_owner_column_can_reference_the_resolved_user(url: str) -> None:
    database = await Database.connect(url, max_size=1, wait=1)
    try:
        with use_database(database):
            await Note.acreate(id=note_id(3, 0), owner_id="acc-bob", title="theirs")
            await Note.acreate(id=note_id(3, 1), owner_id="acc-alice", title="hers")
    finally:
        database.close()
    app = Hinoki(include=[AccountNotes], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        listed = await client.get("/by-account", headers=ALICE)
        assert [i["title"] for i in listed.body["items"]] == ["hers"]
        foreign = await client.get(f"/by-account/{note_id(3, 0)}", headers=ALICE)
        missing = await client.get(f"/by-account/{MISSING}", headers=ALICE)
        assert (foreign.status, foreign.body["error"]) == (404, missing.body["error"])
        created = await client.post(
            "/by-account", json={"title": "new", "tag_ids": []}, headers=ALICE
        )
        assert (created.status, created.body["owner_id"]) == (201, "acc-alice")
        unknown = await client.get("/by-account", headers=bearer(sub="nobody"))
        assert unknown.status == 403
        assert unknown.body["error"] == "unknown_user"


# Subjects longer than the owner column ---------------------------------------


class LimitedIn(Schema):
    title: str


class LimitedOut(Schema):
    id: UUID
    owner_id: str
    title: str


@crud(
    Limited,
    path="/limited",
    read=LimitedOut,
    create=LimitedIn,
    access=member,
    scope=owned_by(Limited, "owner_id"),
)
class LimitedNotes(API):
    pass


async def test_a_subject_longer_than_the_owner_column_is_refused(url: str) -> None:
    """Pinned: the model's length check refuses the value (422) and stores nothing."""
    app = Hinoki(include=[LimitedNotes], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        fits = await client.post("/limited", json={"title": "ok"}, headers=ALICE)
        long = await client.post(
            "/limited", json={"title": "long"}, headers=bearer(sub="s" * 200)
        )
    assert (fits.status, fits.body["owner_id"]) == (201, "sub-alice")
    assert long.status == 422
    assert await count_rows(url, "SELECT COUNT(*) FROM or_limited") == 1


def test_a_max_length_owner_column_sends_create_to_the_python_lane() -> None:
    app = Hinoki(include=[LimitedNotes], modules=[DatabaseModule("sqlite://:x:")])
    pipeline = Pipeline(app)
    lanes = [(b.route.method, select_crud_plan(b, pipeline)) for b in pipeline.bindings]
    assert [m for m, _ in lanes if m == "GET"] == ["GET", "GET"]
    assert all(plan[0] is not None for m, plan in lanes if m == "GET")
    assert [plan for m, plan in lanes if m == "POST"] == [
        (None, "custom_or_unsupported_model")
    ]


def test_own_rows_remains_a_links_entry_not_a_scope() -> None:
    assert not isinstance(own_rows(Tag, "owner_id"), RowScope)


@crud(
    Note,
    path="/w-wide",
    read=NoteOut,
    create=NoteIn,
    update=NotePatch,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
)
class WidenedReadBack(API):
    def written_queryset(self, principal: Caller[Any] | None) -> QuerySet[Note]:
        return Note.all()


@crud(
    Note,
    path="/w-other",
    read=NoteOut,
    create=NoteIn,
    access=member,
    scope=note_owner,
    links={"tags": tag_owner},
)
class OtherOwnerReadBack(API):
    def written_queryset(self, principal: Caller[Any] | None) -> QuerySet[Note]:
        return Note.filter(owner_id="sub-bob")


async def test_written_queryset_cannot_cross_the_scope(url: str) -> None:
    app = Hinoki(
        include=[WidenedReadBack, OtherOwnerReadBack], modules=[DatabaseModule(url)]
    )
    before = await count_rows(url, "SELECT COUNT(*) FROM or_notes")
    async with ASGIClient(app) as client:
        created = await client.post("/w-wide", json=NEW, headers=ALICE)
        assert (created.status, created.body["owner_id"]) == (201, "sub-alice")
        patched = await client.patch(
            f"/w-wide/{ALICE_FIRST}", json={"title": "kept"}, headers=ALICE
        )
        assert (patched.status, patched.body["owner_id"]) == (200, "sub-alice")
        # A read-back that points at Bob's rows never returns one: the scope is
        # ANDed in, nothing is found, and the write is rolled back.
        crossed = await client.post("/w-other", json=NEW, headers=ALICE)
    assert crossed.status >= 400
    assert "sub-bob" not in json.dumps(crossed.body)
    assert await count_rows(url, "SELECT COUNT(*) FROM or_notes") == before + 1


async def test_bobs_links_stay_untouched_after_alice_acts(url: str) -> None:
    bridge = Note.__bridges__[0].__table__
    app = Hinoki(include=[Notes], modules=[DatabaseModule(url)])

    async def links() -> int:
        return await count_rows(url, f"SELECT COUNT(*) FROM {bridge}")  # noqa: S608

    async with ASGIClient(app) as client:
        bobs = await client.post(
            "/notes", json={"title": "b", "tag_ids": [str(BOB_TAG)]}, headers=BOB
        )
        assert bobs.status == 201
        assert await links() == 1
        mine = await client.post(
            "/notes", json={"title": "a", "tag_ids": [str(ALICE_TAG)]}, headers=ALICE
        )
        assert await links() == 2
        item = mine.body["id"]
        cleared = await client.patch(
            f"/notes/{item}", json={"tag_ids": []}, headers=ALICE
        )
        assert cleared.status == 200
        steal = await client.patch(
            f"/notes/{item}", json={"tag_ids": [str(BOB_TAG)]}, headers=ALICE
        )
        assert steal.status == 422
        assert (await client.delete(f"/notes/{item}", headers=ALICE)).status == 204
        foreign = await client.patch(
            f"/notes/{bobs.body['id']}", json={"tag_ids": []}, headers=ALICE
        )
        assert foreign.status == 404
        assert (
            await client.delete(f"/notes/{bobs.body['id']}", headers=ALICE)
        ).status == 404
        again = await client.get(f"/notes/{bobs.body['id']}", headers=BOB)
    assert await links() == 1
    assert again.body["tag_ids"] == [str(BOB_TAG)]
