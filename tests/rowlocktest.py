"""``QuerySet.for_update``: compiled SQL, where it applies and what refuses it.
Behaviour between two connections is in ``rowlockpgtest.py``."""

import logging
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from hinoki import API, Hinoki, core, http
from hinoki.db import Database, DatabaseError, DatabaseModule, LockNotAvailable
from hinoki.errors import FieldError
from hinoki.orm import Model, QuerySet, field, soft_delete
from hinoki.orm.keyset import fetch_page, prepare
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.pagination import CursorPagination, CursorParams, PageParams
from hinoki.resources import crud
from hinoki.runtime.nativeproof import native_refusal
from hinoki.testing import ASGIClient
from tests.lockingsupport import (
    BACKENDS,
    Author,
    Post,
    PostOut,
    Tag,
    Tagged,
    backend_url,
    prepared,
)


@pytest.fixture(params=BACKENDS)
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return backend_url(request.param, tmp_path)


@pytest.fixture
async def db(url: str) -> AsyncIterator[Database]:
    async for database in prepared(url):
        await Author.acreate(id=1, country="IT")
        await Post.acreate(id=1, author_id=1)
        await Post.acreate(id=2)
        yield database


@pytest.mark.parametrize(
    ("options", "tail"),
    [
        ({}, ""),
        ({"nowait": True}, " NOWAIT"),
        ({"skip_locked": True}, " SKIP LOCKED"),
    ],
)
def test_the_clause_per_dialect(options: dict[str, bool], tail: str) -> None:
    query = Post.filter(id=1).limit(2).for_update(**options)
    sql, _ = query.compile(dialect="postgres")
    assert sql.endswith(f'LIMIT $2 FOR UPDATE OF "lk_posts"{tail}')
    for dialect in ("mysql", "mariadb"):
        assert query.compile(dialect=dialect)[0].endswith(f"LIMIT ? FOR UPDATE{tail}")
    if not options:
        assert query.compile(dialect="sqlite")[0].endswith("LIMIT ?2")
        return
    with pytest.raises(FieldError, match="not supported on SQLite"):
        query.compile(dialect="sqlite")


def test_joins_lock_only_the_base_table_or_are_refused() -> None:
    for query in (
        Post.all().select_related("author").for_update(),
        Post.filter(author__country="IT").for_update(),
        Post.all().for_update().exclude(author__country="IT"),
    ):
        assert query.compile(dialect="postgres")[0].endswith(
            ' FOR UPDATE OF "lk_posts"'
        )
        for dialect in ("mysql", "mariadb"):
            with pytest.raises(FieldError, match="cannot lock a joined query"):
                query.compile(dialect=dialect)


def test_a_many_to_many_condition_keeps_the_lock_on_the_outer_rows() -> None:
    for query in (
        Tagged.filter(tags__name="x").for_update(),
        Tagged.all().for_update().filter(tags__name="x").filter(id=1),
    ):
        sql, _ = query.compile(dialect="postgres")
        assert sql.count("FOR UPDATE") == 1
        assert sql.endswith(' FOR UPDATE OF "lk_tagged"')


def test_the_options() -> None:
    with pytest.raises(FieldError, match="nowait or skip_locked, not both"):
        Post.all().for_update(nowait=True, skip_locked=True)
    twice = Post.all().for_update(nowait=True).for_update()
    assert twice.lock == "wait"
    with pytest.raises(ValueError, match="unknown lock mode"):
        core.compile_query("select", "t", columns=["id"], lock="share")


@soft_delete()
class Shelf(Model, table="lk_shelves"):
    id: int = field(primary_key=True)
    deleted_at: datetime | None = None


def test_every_constructor_and_copy_carries_the_slot() -> None:
    made: list[QuerySet[Any]] = [
        Post.all(),
        Post.filter(id=1),
        Post.exclude(id=1),
        Shelf.with_deleted(),
        Shelf.only_deleted(),
        Tagged.filter(tags__name="x"),
        Post.all().derive(order=()),
    ]
    assert [object.__getattribute__(query, "lock") for query in made] == [None] * 7
    for query in made:
        locked = query.for_update(skip_locked=True)
        assert locked.derive(order=()).lock == "skip_locked"
        assert locked.limit(1).lock == "skip_locked"
    assert Post.all().for_update().select_related("author").lock == "wait"
    linked = Tagged.all().for_update().filter(tags__name="x")
    assert linked.lock == linked.filter(id=1).lock == "wait"
    assert Post.all().lock is None


def test_a_locked_statement_never_enters_the_cache() -> None:
    base = Post.filter(id=1)
    for first, second in ((base.for_update(), base), (base, base.for_update())):
        texts = [first.compile()[0], second.compile()[0], first.compile()[0]]
        assert [("FOR UPDATE" in text) for text in texts] == [
            first.lock is not None,
            second.lock is not None,
            first.lock is not None,
        ]


async def test_it_needs_a_transaction_when_it_runs(db: Database) -> None:
    query = Post.filter(id=1).for_update()  # building one needs nothing
    with pytest.raises(DatabaseError, match="needs an open transaction"):
        await query
    with pytest.raises(DatabaseError, match="needs an open transaction"):
        await query.fetch_compiled(db, *query.compile(dialect=db.dialect))
    async with db.atomic():
        assert [row.id for row in await query] == [1]
        assert (await query.aget()).id == 1
        assert await query.afirst() is not None
        assert await query.aexists()
        related = await query.select_related("author").aget()
        assert related.author is not None


async def test_a_locked_read_then_save(db: Database) -> None:
    async with db.atomic():
        row = await Post.filter(id=1).for_update().aget()
        row.score += 1
        await row.asave()
    assert (await Post.aget(id=1)).score == 1


REFUSED = [
    ("acount", lambda q: q.acount()),
    ("apaginate", lambda q: q.apaginate()),
    ("apaginate", lambda q: q.apaginate(PageParams(1, 5), concurrent=True)),
    ("apaginate_offset", lambda q: q.apaginate_offset()),
    ("apaginate_cursor", lambda q: q.apaginate_cursor(cursor_params())),
    ("aproject", lambda q: q.aproject(PostOut)),
    ("aget_as", lambda q: q.aget_as(PostOut)),
    ("aget_or_none_as", lambda q: q.aget_or_none_as(PostOut)),
    ("apaginate_as", lambda q: q.apaginate_as(PostOut)),
]


def cursor_params() -> CursorParams:
    return CursorParams(2, None, CursorPagination(secret="s" * 32))


@pytest.mark.parametrize(("action", "call"), REFUSED)
async def test_reads_that_cannot_lock_say_so(
    db: Database, action: str, call: Any
) -> None:
    async with db.atomic():
        with pytest.raises(FieldError, match=f"{action} cannot run on a for_update"):
            await call(Post.all().for_update())


async def test_a_cursor_page_is_refused_on_every_path(db: Database) -> None:
    locked = Post.all().for_update()
    refusal = "cannot run on a cursor page"
    for query in (locked, Tagged.filter(tags__name="x").for_update()):
        with pytest.raises(FieldError, match=refusal):
            query.compile(dialect=db.dialect, keyset=([("id", False)], [1]))
    with pytest.raises(FieldError, match=refusal):
        prepare(locked, cursor_params())
    with pytest.raises(FieldError, match=refusal):
        await fetch_page(locked, cursor_params())


@crud(Post, path="/cursor", read=PostOut, pagination=CursorPagination(secret="s" * 32))
class LockedCursor(API):
    async def get_queryset(self, principal: Any) -> QuerySet[Post]:
        return Post.all().for_update()


@crud(Post, path="/pages", read=PostOut)
class LockedPages(API):
    async def get_queryset(self, principal: Any) -> QuerySet[Post]:
        return Post.all().for_update()


async def test_a_locked_generated_list_fails(
    db: Database, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    app = Hinoki(modules=[DatabaseModule(url)], include=[LockedCursor, LockedPages])
    with caplog.at_level(logging.ERROR):
        async with ASGIClient(app) as client:
            assert (await client.get("/cursor")).status == 500
            assert (await client.get("/pages")).status == 500
            assert (await client.get("/pages/1")).status == 500
    assert "cannot run on a cursor page" in caplog.text
    assert "apaginate cannot run on a for_update" in caplog.text
    assert "for_update needs an open transaction" in caplog.text


def test_a_locked_query_leaves_the_row_wire_path() -> None:
    selection = Hinoki(include=[PostPlain]).bindings[0].row_wire
    assert selection is not None
    assert selection.valid_query(Post.all())
    assert not selection.valid_query(Post.all().for_update())


@crud(Post, path="/plain", read=PostOut)
class PostPlain(API):
    pass


async def test_writes_ignore_the_lock(db: Database) -> None:
    locked = Post.filter(id=2).for_update()
    assert (await locked.aupdate({"title": "w"}))[0].title == "w"
    assert await locked.adelete() == 1
    soft = Shelf.filter(id=1).for_update()
    state = table_state(Shelf, db.dialect)
    await db.aexecute("DROP TABLE IF EXISTS lk_shelves")
    await db.aexecute(create_table_sql("lk_shelves", state, db.dialect))
    try:
        assert await soft.adelete() == 0
        assert await soft.arestore() == 0
        assert await soft.ahard_delete() == 0
    finally:
        await db.aexecute("DROP TABLE lk_shelves")


@pytest.mark.parametrize("scope", [Tag.all(), Tag.filter(name="x")])
def test_a_link_scope_cannot_lock(scope: QuerySet[Tag]) -> None:
    with pytest.raises(FieldError, match="the scope cannot use for_update"):
        Tagged.all().prefetch_related(tags=scope.for_update())


@http.get("/locked")
async def locked_read() -> dict[str, int]:
    return {"id": (await Post.filter(id=1).for_update().aget()).id}


def test_the_native_lane_does_not_take_a_locking_handler() -> None:
    assert native_refusal(locked_read) == "for_update is not a native query step"


def test_the_error_is_a_database_error() -> None:
    assert issubclass(LockNotAvailable, DatabaseError)
    assert LockNotAvailable is core.LockNotAvailable
