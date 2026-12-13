"""``APIError(commit=True)``: an error that is answered after the writes commit."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, db, errors, http
from hinoki.blocking import run_sync
from hinoki.db import Database, DatabaseModule
from hinoki.orm import Model, current_database, field, use_database
from hinoki.rules import Project, RuleSet, Transactions
from hinoki.runtime.kiso import KisoWorker
from hinoki.testing import ASGIClient
from tests.kisoservertest import fetch, record_lanes

TABLE = "commit_error_items"
INSERT = f"INSERT INTO {TABLE} (name) VALUES (?)"  # noqa: S608


class AlwaysCommits(errors.Unauthorized):
    code = "always_commits"
    commit = True


@pytest.fixture
def url(tmp_path: Path) -> str:
    return f"sqlite://{tmp_path / 'commit-error.sqlite3'}"


@pytest.fixture
async def database(url: str) -> AsyncIterator[Database]:
    opened = await Database.connect(url, max_size=2)
    await opened.aexecute(f"CREATE TABLE {TABLE} (name text PRIMARY KEY)")
    try:
        with use_database(opened):
            yield opened
    finally:
        opened.close()


async def names(database: Database) -> list[str]:
    rows = await database.afetch(f"SELECT name FROM {TABLE} ORDER BY name")  # noqa: S608
    return [row["name"] for row in rows]


async def insert(name: str) -> None:
    await current_database().aexecute(INSERT, name)


@http.post("/keyword", atomic=True)
async def keyword() -> dict[str, str]:
    await insert("kept")
    raise errors.Unauthorized("expired", commit=True)


@http.post("/plain", atomic=True)
async def plain() -> dict[str, str]:
    await insert("undone")
    raise errors.Unauthorized("expired")


@http.post("/explicit-false", atomic=True)
async def explicit_false() -> dict[str, str]:
    await insert("undone")
    raise errors.Unauthorized("expired", commit=False)


@http.post("/klass", atomic=True)
async def klass() -> dict[str, str]:
    await insert("kept")
    raise AlwaysCommits()


@http.post("/klass-off", atomic=True)
async def klass_off() -> dict[str, str]:
    await insert("undone")
    raise AlwaysCommits(commit=False)


@http.post("/other", atomic=True)
async def other() -> dict[str, str]:
    await insert("undone")
    raise RuntimeError("boom")


@http.post("/nested", atomic=True)
async def nested() -> dict[str, str]:
    await insert("outer")
    async with db.atomic():
        await insert("inner")
        raise errors.Unauthorized("expired", commit=True)


@http.post("/callbacks", atomic=True)
async def callbacks() -> dict[str, str]:
    await insert("kept")
    current_database().after_commit(lambda: CALLS.append("ran"))
    raise errors.Unauthorized("expired", commit=True)


@http.post("/callbacks-rollback", atomic=True)
async def callbacks_rollback() -> dict[str, str]:
    await insert("undone")
    current_database().after_commit(lambda: CALLS.append("ran"))
    raise errors.Unauthorized("expired")


@http.post("/plain-no-tx")
async def no_transaction() -> dict[str, str]:
    raise errors.Unauthorized("expired", commit=True)


CALLS: list[object] = []
ALL = [
    keyword,
    plain,
    explicit_false,
    klass,
    klass_off,
    other,
    nested,
    callbacks,
    callbacks_rollback,
    no_transaction,
]


def client_for(url: str, routes: list[Any] | None = None) -> ASGIClient:
    app = Hinoki(include=routes or ALL, modules=[DatabaseModule(url)])
    return ASGIClient(app)


async def test_the_keyword_commits_the_writes_and_answers_the_error(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        reply = await client.post("/keyword")
    assert reply.status == 401
    assert reply.body["error"] == "unauthorized"
    assert await names(database) == ["kept"]


async def test_without_the_flag_the_writes_are_undone(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        plain_reply = await client.post("/plain")
        false_reply = await client.post("/explicit-false")
    assert (plain_reply.status, false_reply.status) == (401, 401)
    assert await names(database) == []


async def test_the_class_attribute_commits_and_the_keyword_overrides_it(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        committed = await client.post("/klass")
        assert await names(database) == ["kept"]
        undone = await client.post("/klass-off")
    assert (committed.status, undone.status) == (401, 401)
    assert committed.body["error"] == "always_commits"
    assert await names(database) == ["kept"]


async def test_any_other_exception_still_rolls_back(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        reply = await client.post("/other")
    assert reply.status == 500
    assert await names(database) == []


async def test_an_error_crossing_a_nested_scope_keeps_only_the_outer_writes(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        reply = await client.post("/nested")
    assert reply.status == 401
    assert await names(database) == ["outer"]


async def test_after_commit_callbacks_run_once_only_when_committed(
    database: Database, url: str
) -> None:
    CALLS.clear()
    async with client_for(url) as client:
        await client.post("/callbacks-rollback")
        assert CALLS == []
        await client.post("/callbacks")
    assert len(CALLS) == 1
    assert await names(database) == ["kept"]


async def test_the_flag_without_a_transaction_is_a_plain_error(
    database: Database, url: str
) -> None:
    async with client_for(url) as client:
        reply = await client.post("/plain-no-tx")
    assert reply.status == 401


async def test_a_sync_handler_commits_on_the_flag(database: Database, url: str) -> None:
    @http.post("/sync-block")
    def sync_block() -> dict[str, str]:
        with db.atomic():
            run_insert("kept")
            raise errors.Unauthorized("expired", commit=True)

    async with client_for(url, [sync_block]) as client:
        reply = await client.post("/sync-block")
    assert reply.status == 401
    assert await names(database) == ["kept"]


def run_insert(name: str) -> None:
    run_sync(insert(name))


async def test_the_inner_scope_of_a_function_decorator_rolls_back_but_the_outer_commits(
    database: Database, url: str
) -> None:
    @db.atomic
    async def inner() -> None:
        await insert("inner")
        raise errors.Unauthorized("expired", commit=True)

    @http.post("/decorated", atomic=True)
    async def decorated() -> dict[str, str]:
        await insert("outer")
        await inner()
        return {}

    async with client_for(url, [decorated]) as client:
        reply = await client.post("/decorated")
    assert reply.status == 401
    assert await names(database) == ["outer"]


async def test_the_error_formatter_receives_the_committed_error(
    database: Database, url: str
) -> None:
    seen: list[errors.ErrorEvent] = []

    def formatter(event: errors.ErrorEvent) -> None:
        seen.append(event)

    app = Hinoki(
        include=[keyword], modules=[DatabaseModule(url)], error_formatter=formatter
    )
    async with ASGIClient(app) as client:
        reply = await client.post("/keyword")
    assert reply.status == 401
    assert [(e.status, e.code) for e in seen] == [(401, "unauthorized")]
    assert await names(database) == ["kept"]


async def test_the_kiso_server_commits_on_the_flag_and_answers_the_error(
    database: Database, url: str
) -> None:
    app = Hinoki(include=[keyword, plain], modules=[DatabaseModule(url)])
    worker = KisoWorker(app, "127.0.0.1", 0)
    port = await worker.start()
    try:
        lanes = record_lanes(worker)
        committed = await fetch(port, "POST", "/keyword", "")
        undone = await fetch(port, "POST", "/plain", "")
    finally:
        await worker.stop()
    assert (committed.status, undone.status) == (401, 401)
    assert len(lanes) == 2
    assert await names(database) == ["kept"]


def test_a_route_that_commits_on_error_still_satisfies_the_rule() -> None:
    app = Hinoki(include=[keyword])
    assert RuleSet(Transactions.require_atomic()).run(Project(app)) == []


async def test_a_failing_commit_replaces_the_error(tmp_path: Path) -> None:
    opened = await Database.connect(f"sqlite://{tmp_path / 'fk.sqlite3'}", max_size=1)
    try:
        await opened.aexecute("PRAGMA foreign_keys = ON")
        await opened.aexecute("CREATE TABLE fk_parent (id INTEGER PRIMARY KEY)")
        await opened.aexecute(
            "CREATE TABLE fk_child (id INTEGER PRIMARY KEY, parent_id INTEGER "
            "NOT NULL REFERENCES fk_parent(id) DEFERRABLE INITIALLY DEFERRED)"
        )

        async def write_then_fail() -> None:
            async with db.atomic():
                await opened.aexecute(
                    "INSERT INTO fk_child (id, parent_id) VALUES (1, 9)"
                )
                raise errors.Unauthorized("expired", commit=True)

        with use_database(opened), pytest.raises(db.ForeignKeyViolation):
            await write_then_fail()
        rows = await opened.afetch("SELECT id FROM fk_child")
        assert list(rows) == []
    finally:
        opened.close()


class CommitForbidden(errors.Forbidden):
    code = "commit_forbidden"
    commit = True


class TruthyCommitAttr(errors.Unauthorized):
    code = "truthy_commit"
    commit = "deadbeef"  # type: ignore[assignment]


class CommitMethodError(errors.Unauthorized):
    code = "commit_method"

    def commit(self) -> None:  # type: ignore[override]
        pass


class HookedItem(Model, table=TABLE):
    name: str = field(primary_key=True)

    def before_create(self) -> None:
        if self.name == "c":
            raise CommitForbidden("stop at c")

    def after_create(self) -> None:
        if self.name == "single":
            raise CommitForbidden("stop after create")


async def test_internal_orm_bulk_and_save_scopes_never_honour_commit_on_error(
    database: Database, url: str
) -> None:
    @http.post("/bulk-non-atomic")
    async def bulk_non_atomic() -> dict[str, str]:
        await HookedItem.abulk_create([{"name": "a"}, {"name": "b"}, {"name": "c"}])
        return {}

    @http.post("/save-non-atomic")
    async def save_non_atomic() -> dict[str, str]:
        await HookedItem(name="single").asave()
        return {}

    async with client_for(url, [bulk_non_atomic, save_non_atomic]) as client:
        bulk_reply = await client.post("/bulk-non-atomic")
        save_reply = await client.post("/save-non-atomic")
    assert bulk_reply.status == 403
    assert save_reply.status == 403
    assert await names(database) == []


async def test_truthy_non_bool_commit_attribute_does_not_commit(
    database: Database, url: str
) -> None:
    @http.post("/truthy-attr", atomic=True)
    async def truthy_attr() -> dict[str, str]:
        await insert("undone-attr")
        raise TruthyCommitAttr()

    @http.post("/truthy-method", atomic=True)
    async def truthy_method() -> dict[str, str]:
        await insert("undone-method")
        raise CommitMethodError()

    async with client_for(url, [truthy_attr, truthy_method]) as client:
        r1 = await client.post("/truthy-attr")
        r2 = await client.post("/truthy-method")
    assert (r1.status, r2.status) == (401, 401)
    assert await names(database) == []


def test_commit_flag_must_be_bool() -> None:
    with pytest.raises(TypeError, match="commit"):
        errors.Unauthorized("expired", commit="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="commit"):
        errors.Unauthorized("expired", commit=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="commit"):
        errors.define(
            "BadCommitType",
            code="bad_commit",
            status=400,
            message="bad",
            commit="yes",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="commit"):
        errors.define(
            "IntCommitType",
            code="int_commit",
            status=400,
            message="bad",
            commit=1,  # type: ignore[arg-type]
        )
