"""Sync hooks that write a related row, and retries of a deadlocked write."""

import asyncio
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import pytest

from hinoki import API, UNSET, Field, Hinoki, Schema, Unset, crud, http
from hinoki.db import Database, DatabaseModule, Deadlock
from hinoki.errors import APIError, InputErrors, ValidationType
from hinoki.orm import Model, QuerySet, SoftDeleteModel, field, migrator, use_database
from hinoki.orm.migrations import plan
from hinoki.request import Request
from hinoki.resources import RowScope, SoftDeleteMixin
from hinoki.routing import REPEATABLE
from tests.harness import Pool
from tests.relationwritetest import (
    ANN,
    Account,
    Bag,
    Card,
    Child,
    Label,
    Out,
    Owned,
    Patch,
    Pinned,
    ShareKind,
    Tagged,
    Ticket,
    account,
    cards_of_ann,
    database,  # noqa: F401 - the fixture
    send,
    writer,
)


def bump(account_id: UUID) -> None:
    Account.filter(id=account_id).update({"owner": "ann"})


class SyncStore(API):
    def store(self, values: dict[str, Any], caller: Any) -> Card:
        item = Card.create(**values)
        bump(item.account_id)
        return item

    def change(
        self, item: Card, scoped: Any, values: dict[str, Any], caller: Any
    ) -> Card:
        scoped.update(values)
        bump(item.account_id)
        return Card.get(id=item.id)


class Named(Schema):
    title: str
    account_id: UUID


def built(base: type[API]) -> type[API]:
    return crud(
        Card,
        path="/sync",
        read=Out,
        create=Named,
        update=Patch,
        access=writer,
        scope=cards_of_ann(),
    )(base)


async def mounted(pool: Pool, database: ShareKind, resource: type[API]) -> Any:  # noqa: F811
    app = Hinoki(include=[resource])
    app.install(DatabaseModule(database[0], max_size=8))
    return await pool.start(app)


async def served(pool: Pool, database: ShareKind, base: type[API]) -> Any:  # noqa: F811
    app = Hinoki(include=[built(base)])
    app.install(DatabaseModule(database[0], max_size=32, wait=10))
    return await pool.start(app)


@pytest.mark.parametrize("method", ["PATCH", "POST"])
async def test_a_sync_hook_that_writes_the_parent_does_not_stall(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    method: str,
) -> None:
    client = await served(pool, database, SyncStore)
    ann = await account("ann")
    cards = [await Card.acreate(title="mine", account_id=ann.id) for _ in range(20)]

    async def write(card: Card) -> Any:
        if method == "PATCH":
            return await send(client, "PATCH", f"/sync/{card.id}")
        return await client.request(
            "POST",
            "/sync",
            f'{{"title": "made", "account_id": "{ann.id}"}}'.encode(),
            content_type="application/json",
            headers=ANN,
        )

    replies = await asyncio.wait_for(asyncio.gather(*map(write, cards)), 15)
    assert {reply.status for reply in replies} <= {200, 201}


async def test_each_attempt_gets_values_of_its_own(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    seen: list[list[str]] = []

    class Tags(Schema):
        tags: list[str]

    class Listed(Schema):
        id: UUID
        tags: list[str]

    class Failing(API):
        async def store(self, values: dict[str, Any], caller: Any) -> Bag:
            values["tags"].append("auto")
            seen.append(list(values["tags"]))
            if len(seen) == 1:
                raise Deadlock("deadlock")
            return await Bag.acreate(**values)

    declared = crud(Bag, path="/bags", read=Listed, create=Tags, access=writer)
    app = Hinoki(include=[declared(Failing)])
    app.install(DatabaseModule(database[0], max_size=3))
    client = await pool.start(app)
    reply = await client.request(
        "POST",
        "/bags",
        b'{"tags": ["u"]}',
        content_type="application/json",
        headers=ANN,
    )
    assert reply.status == 201, reply.body
    assert seen == [["u", "auto"], ["u", "auto"]]


async def test_a_handwritten_action_that_copies_a_generated_one_is_not_repeated(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    tries: list[int] = []
    generated = crud(Card, path="/a", read=Out, delete=True, access=writer).api()
    removed = next(r for r in generated.routes() if r.method == "DELETE")

    async def remove(self: API, request: Request, item_id: UUID) -> None:
        tries.append(1)
        raise Deadlock("deadlock")

    # What ``functools.wraps`` copies from a generated action.
    for name in ("hinoki_declared_at", "hinoki_repeatable"):
        setattr(remove, name, getattr(removed.handler, name))

    class Own(API, path="/own"):
        pass

    Own.remove = http.delete("/{item_id}", access=writer, atomic=True)(remove)  # type: ignore[attr-defined]
    app = Hinoki(include=[Own])
    app.install(DatabaseModule(database[0], max_size=3))
    client = await pool.start(app)
    assert (await send(client, "DELETE", f"/own/{UUID(int=1)}")).status == 500
    assert len(tries) == 1


class Moved(Schema):
    title: Annotated[str, Field(min_length=3, max_length=40)] | Unset = UNSET
    account_id: UUID | Unset = UNSET


class BadPayload(APIError):
    status = 400
    code = "bad_payload"
    message = "Invalid payload."


def moving(seen: list[str], *, lock_item: bool = False) -> type[API]:
    class Seeing(API):
        def change(
            self, item: Card, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Card:
            seen.append(item.title)
            scoped.update(values)
            return Card.get(id=item.id)

    return crud(
        Card,
        path="/moved",
        read=Out,
        update=Moved,
        access=writer,
        scope=cards_of_ann(),
        lock_item=lock_item,
        input_errors=InputErrors(
            defer=(ValidationType.MIN_LENGTH,), deferred=BadPayload
        ),
    )(Seeing)


async def patch(client: Any, card: UUID, body: str) -> Any:
    return await client.request(
        "PATCH",
        f"/moved/{card}",
        body.encode(),
        content_type="application/json",
        headers=ANN,
    )


async def test_a_deferred_check_still_answers_after_the_row_lookup(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    client = await mounted(pool, database, moving([]))
    bob = await account("bob")
    theirs = await Card.acreate(title="theirs", account_id=bob.id)
    reply = await patch(
        client, theirs.id, f'{{"title": "x", "account_id": "{bob.id}"}}'
    )
    assert reply.status == 404, reply.body
    unknown = await patch(client, UUID(int=1), f'{{"account_id": "{bob.id}"}}')
    assert unknown.status == 404, unknown.body


async def test_a_move_hands_the_hook_the_row_as_it_is_after_the_wait(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect not in {"mysql", "mariadb"}:
        pytest.skip("elsewhere an unlocked resource reads the row before it waits")
    seen: list[str] = []
    client = await mounted(pool, database, moving(seen, lock_item=True))
    here, there = await account("ann"), await account("ann")
    card = await Card.acreate(title="old", account_id=here.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Card.filter(id=card.id).aupdate({"title": "new"})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        body = f'{{"account_id": "{there.id}"}}'
        waiting = asyncio.create_task(patch(client, card.id, body))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body
    assert seen == ["new"]


class Binned(SoftDeleteModel, table="rs_binned"):
    id: int = field(primary_key=True)
    title: str = field(max_length=20, default="kept")


class BinnedOut(Schema):
    id: int
    title: str


class BinnedIn(Schema):
    id: int


class BinnedPatch(Schema):
    title: str | Unset = UNSET


class Restorable(SoftDeleteMixin):
    pass


def test_every_generated_write_is_marked_to_be_run_again() -> None:
    declared = crud(
        Binned,
        path="/binned",
        read=BinnedOut,
        create=BinnedIn,
        update=BinnedPatch,
        delete=True,
        item_name="binned_id",
        access=writer,
    )

    class Marked(SoftDeleteMixin):
        pass

    writes = [r for r in declared(Marked).routes() if r.method != "GET"]
    assert len(writes) == 4
    for route in writes:
        assert getattr(route.handler, REPEATABLE) is route.handler, route.path


async def test_a_deadlocked_restore_is_run_again(
    pool: Pool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite://{tmp_path / 'r.sqlite3'}"
    connection = await Database.connect(url)
    plan([Binned], tmp_path, "initial", dialect=connection.dialect)
    await migrator.apply(connection, tmp_path)
    with use_database(connection):
        await Binned.acreate(id=1)
        await Binned.all().filter(id=1).adelete()
    tries: list[int] = []

    async def lose_once(*_args: Any) -> None:
        tries.append(1)
        if len(tries) == 1:
            raise Deadlock("deadlock")

    monkeypatch.setattr("hinoki.resources.record_audit", lose_once)
    resource = crud(Binned, path="/binned", read=BinnedOut, delete=True, access=writer)(
        Restorable
    )
    client = await mounted(pool, (url, connection), resource)
    reply = await client.request("POST", "/binned/1/restore", headers=ANN)
    connection.close()
    assert reply.status == 200, reply.body
    assert len(tries) == 2


class SyncShape(API):
    def to_schema(self, item: Card) -> Any:
        return Out(id=item.id, title=item.title)

    @http.post("/{item_id}/bump", access=writer, atomic=True)
    def bump_parent(self, request: Request, item_id: UUID) -> Out:
        bump(Card.get(id=item_id).account_id)
        return Out(id=item_id, title="bumped")


async def test_sync_shaping_and_a_sync_action_on_the_parent_do_not_stall(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    app = Hinoki(include=[built(SyncShape)])
    app.install(DatabaseModule(database[0], max_size=32, wait=10))
    client = await pool.start(app)
    ann = await account("ann")
    cards = [await Card.acreate(title="mine", account_id=ann.id) for _ in range(20)]
    calls = [send(client, "PATCH", f"/sync/{card.id}") for card in cards]
    calls += [send(client, "POST", f"/sync/{card.id}/bump") for card in cards]
    replies = await asyncio.wait_for(asyncio.gather(*calls), 15)
    assert {reply.status for reply in replies} == {200}


@pytest.mark.parametrize("held", ["item", "parent"])
async def test_a_refused_write_waits_for_no_lock_of_another_tenant(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    held: str,
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: it takes no row locks")
    client = await mounted(pool, database, moving([]))
    ann, bob = await account("ann"), await account("bob")
    mine = await Card.acreate(title="mine", account_id=ann.id)
    theirs = await Card.acreate(title="theirs", account_id=bob.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    locked, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                if held == "item":
                    await Card.filter(id=theirs.id).for_update().aget()
                else:
                    await Account.filter(id=bob.id).for_update().aget()
                locked.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await locked.wait()
        card = theirs if held == "item" else mine
        call = patch(client, card.id, f'{{"account_id": "{bob.id}"}}')
        reply = await asyncio.wait_for(call, 3)
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status in {403, 404, 422}, reply.body


class Titled(Schema):
    id: UUID
    title: str


def recording(shape: str, seen: list[str]) -> type[API]:
    """A resource whose hooks record the title of the row they are handed."""
    model: Any = Owned if shape == "owner" else Card
    options: dict[str, Any] = {}
    if shape == "owner":
        options = {"owner": "owner", "identity_key": str}
    if shape == "relation":
        options = {"scope": cards_of_ann()}

    class Recording(API):
        async def change(
            self, item: Any, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Any:
            # ``item`` was read without a lock: the documented way to the
            # row as it is now.
            current = await model.filter(id=item.id).for_update().aget()
            seen.append(current.title)
            await scoped.aupdate(values)
            return await model.aget(id=item.id)

        async def remove(self, item: Any, scoped: Any, caller: Any) -> bool:
            current = await model.filter(id=item.id).for_update().aget()
            seen.append(current.title)
            return bool(await scoped.adelete())

    return crud(
        model,
        path="/seen",
        read=Titled,
        update=Patch,
        delete=True,
        access=writer,
        **options,
    )(Recording)


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize("shape", ["plain", "owner", "relation"])
async def test_a_hook_can_lock_and_read_the_row_as_it_is_after_the_wait(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    shape: str,
    method: str,
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    seen: list[str] = []
    client = await mounted(pool, database, recording(shape, seen))
    if shape == "owner":
        row: Any = await Owned.acreate(owner="ann", title="old")
    else:
        row = await Card.acreate(title="old", account_id=(await account("ann")).id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await type(row).filter(id=row.id).aupdate({"title": "new"})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        waiting = asyncio.create_task(send(client, method, f"/seen/{row.id}"))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status in {200, 204}, reply.body
    assert seen == ["new"]


@pytest.mark.parametrize("hook", ["parent_first", "default"])
async def test_writes_beside_an_action_that_locks_the_parent_first(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    hook: str,
) -> None:
    class ParentFirst(API):
        async def change(
            self, item: Card, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Card:
            await Account.filter(id=item.account_id).for_update().aget()
            await asyncio.sleep(0.01)
            await scoped.aupdate(values)
            return await Card.filter(id=item.id).aget()

    class Default(API):
        pass

    base: type[API] = ParentFirst if hook == "parent_first" else Default

    class Touching(base):  # type: ignore[valid-type, misc]
        @http.post("/{item_id}/touch", access=writer, atomic=True)
        async def touch(self, request: Request, item_id: UUID) -> Out:
            card = await Card.filter(id=item_id).aget()
            await Account.filter(id=card.account_id).for_update().aget()
            await asyncio.sleep(0.01)
            await Card.filter(id=item_id).aupdate({"title": "touched"})
            return Out(id=item_id, title="touched")

    declared = crud(
        Card,
        path="/sync",
        read=Out,
        update=Patch,
        access=writer,
        scope=cards_of_ann(),
    )
    client = await mounted(pool, database, declared(Touching))
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)
    failed: list[str] = []
    for _ in range(12):
        calls = [send(client, "PATCH", f"/sync/{card.id}") for _ in range(20)]
        calls += [send(client, "POST", f"/sync/{card.id}/touch") for _ in range(10)]
        first = await send(client, "POST", f"/sync/{card.id}/touch")
        assert first.status == 200, (first.status, first.body)
        replies = await asyncio.wait_for(asyncio.gather(*calls), 60)
        failed += [
            "patch" if index < 20 else "action"
            for index, reply in enumerate(replies)
            if reply.status != 200
        ]
    assert not failed, {name: failed.count(name) for name in set(failed)}


async def test_a_write_that_leaves_the_row_alone_answers_it_as_it_is_now(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")

    class Untouched(API):
        pass

    client = await mounted(pool, database, built(Untouched))
    card = await Card.acreate(title="old", account_id=(await account("ann")).id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Card.filter(id=card.id).aupdate({"title": "new"})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        call = client.request(
            "PATCH",
            f"/sync/{card.id}",
            b"{}",
            content_type="application/json",
            headers=ANN,
        )
        waiting = asyncio.create_task(call)
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body
    if connection.dialect != "postgres":  # PostgreSQL does not wait here
        assert reply.body["title"] == "new"


class Nested(Model, table="rs_nested"):
    id: int = field(primary_key=True)
    depth: int = 0

    def before_save(self) -> None:
        if self.depth < 8:
            Nested(id=self.id + 1, depth=self.depth + 1).save()


class NestedBody(Schema):
    id: int
    depth: int


async def test_a_def_crud_hook_takes_no_model_hook_level(
    pool: Pool, tmp_path: Path
) -> None:
    class Deep(API):
        def store(self, values: dict[str, Any], caller: Any) -> Nested:
            return Nested.create(**values)

    url = f"sqlite://{tmp_path / 'n.sqlite3'}"
    connection = await Database.connect(url)
    plan([Nested], tmp_path, "initial", dialect=connection.dialect)
    await migrator.apply(connection, tmp_path)
    declared = crud(
        Nested, path="/n", read=NestedBody, create=NestedBody, access=writer
    )
    client = await mounted(pool, (url, connection), declared(Deep))
    reply = await client.request(  # eight model hooks, the most there may be
        "POST",
        "/n",
        b'{"id": 1, "depth": 1}',
        content_type="application/json",
        headers=ANN,
    )
    connection.close()
    assert reply.status == 201, reply.body


async def test_shutdown_waits_for_a_def_crud_hook_it_gave_up_on(
    pool: Pool, tmp_path: Path
) -> None:
    started, finished = threading.Event(), threading.Event()

    class Slow(API):
        def change(
            self, item: Any, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Any:
            started.set()
            time.sleep(0.5)
            finished.set()
            return item

    url = f"sqlite://{tmp_path / 's.sqlite3'}"
    connection = await Database.connect(url)
    plan([Owned], tmp_path, "initial", dialect=connection.dialect)
    await migrator.apply(connection, tmp_path)
    declared = crud(Owned, path="/s", read=Titled, update=Patch, access=writer)
    app = Hinoki(include=[declared(Slow)])
    app.install(DatabaseModule(url))
    client = await pool.start(app)
    with use_database(connection):
        row = await Owned.acreate(owner="ann", title="old")
    call = asyncio.create_task(send(client, "PATCH", f"/s/{row.id}"))
    while not started.is_set():
        await asyncio.sleep(0.01)
    call.cancel()
    assert await client.lifespan_event("shutdown") == "lifespan.shutdown.complete"
    pool.clients.remove(client)
    assert finished.is_set()
    connection.close()


async def test_a_server_column_changed_during_the_wait_is_not_blamed_on_the_hook(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")

    class Plain(API):
        pass

    declared = crud(
        Owned,
        path="/a",
        read=Titled,
        update=Patch,
        access=writer,
        assign={"owner": str},
    )
    client = await mounted(pool, database, declared(Plain))
    row = await Owned.acreate(owner="ann", title="old")
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Owned.filter(id=row.id).aupdate({"owner": "zed"})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        waiting = asyncio.create_task(send(client, "PATCH", f"/a/{row.id}"))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body


async def test_a_write_takes_no_lock_on_a_select_related_row(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: it takes no row locks")

    class Labelled(API):
        def get_queryset(self, caller: Any) -> Any:
            return Tagged.all().select_related("label")

        def written_queryset(self, caller: Any) -> Any:
            return Tagged.all().select_related("label")

    declared = crud(
        Tagged,
        path="/t",
        read=Titled,
        update=Patch,
        access=writer,
        scope=RowScope.by_caller(Tagged, "account__owner"),
    )
    client = await mounted(pool, database, declared(Labelled))
    label = await Label.acreate(name="red")
    owner = await account("ann")
    row = await Tagged.acreate(title="old", account_id=owner.id, label_id=label.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    locked, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Label.filter(id=label.id).for_update().aget()
                locked.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await locked.wait()
        call = send(client, "PATCH", f"/t/{row.id}")
        reply = await asyncio.wait_for(call, 3)
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body


@pytest.mark.parametrize(
    ("body", "status"),
    [("move", 200), ("foreign", 422), ("invalid", 400)],
)
async def test_a_move_that_runs_again_answers_as_the_first_run_would(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    body: str,
    status: int,
) -> None:
    runs: list[int] = []

    class Deadlocked(API):
        def get_queryset(self, caller: Any) -> Any:
            runs.append(1)
            if len(runs) == 1:
                raise Deadlock("deadlock")
            return Card.all()

    declared = crud(
        Card,
        path="/sync",
        read=Out,
        update=Moved,
        access=writer,
        scope=cards_of_ann(),
        input_errors=InputErrors(
            defer=(ValidationType.MIN_LENGTH,), deferred=BadPayload
        ),
    )
    client = await mounted(pool, database, declared(Deadlocked))
    ann, two, bob = await account("ann"), await account("ann"), await account("bob")
    card = await Card.acreate(title="mine", account_id=ann.id)
    sent = {
        "move": f'{{"account_id": "{two.id}"}}',
        "foreign": f'{{"account_id": "{bob.id}"}}',
        "invalid": '{"title": ""}',
    }[body]
    reply = await client.request(
        "PATCH",
        f"/sync/{card.id}",
        sent.encode(),
        content_type="application/json",
        headers=ANN,
    )
    assert reply.status == status, reply.body
    assert len(runs) == 2


async def test_a_hook_that_rewrites_a_server_column_is_not_run_every_attempt(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    runs: list[int] = []

    class Guilty(API):
        async def change(
            self, item: Owned, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Owned:
            runs.append(1)
            await scoped.aupdate({"owner": "zed"})
            return await Owned.filter(id=item.id).aget()

    declared = crud(
        Owned,
        path="/g",
        read=Titled,
        update=Patch,
        access=writer,
        assign={"owner": str},
    )
    client = await mounted(pool, database, declared(Guilty))
    row = await Owned.acreate(owner="ann", title="old")
    reply = await send(client, "PATCH", f"/g/{row.id}")
    assert reply.status == 500, reply.body
    assert len(runs) == 2
    assert (await Owned.filter(id=row.id).aget()).owner == "ann"


async def test_a_server_column_race_is_read_afresh_after_a_deadlock_too(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    runs: list[int] = []

    class Raced(API):
        async def change(
            self, item: Owned, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Owned:
            runs.append(1)
            if len(runs) == 1:
                raise Deadlock("deadlock")
            if len(runs) == 2:  # as if another request had changed the column
                return Owned(id=item.id, owner="zed", title=item.title)
            return item

    declared = crud(
        Owned,
        path="/r",
        read=Titled,
        update=Patch,
        access=writer,
        assign={"owner": str},
    )
    client = await mounted(pool, database, declared(Raced))
    row = await Owned.acreate(owner="ann", title="old")
    reply = await send(client, "PATCH", f"/r/{row.id}")
    assert reply.status == 200, reply.body
    assert len(runs) == 3


async def test_a_related_row_made_during_the_wait_is_not_missing(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    seen: list[str | None] = []

    class Labelled(API):
        def get_queryset(self, caller: Any) -> Any:
            return Tagged.all().select_related("label")

        async def change(
            self, item: Tagged, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Tagged:
            seen.append(None if item.label is None else item.label.name)
            return item

    declared = crud(
        Tagged,
        path="/t",
        read=Titled,
        update=Patch,
        access=writer,
        scope=RowScope.by_caller(Tagged, "account__owner"),
        lock_item=True,
    )
    client = await mounted(pool, database, declared(Labelled))
    red = await Label.acreate(name="red")
    owner = await account("ann")
    row = await Tagged.acreate(title="old", account_id=owner.id, label_id=red.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                blue = await Label.acreate(name="blue")
                await Tagged.filter(id=row.id).aupdate({"label_id": blue.id})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        waiting = asyncio.create_task(send(client, "PATCH", f"/t/{row.id}"))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body
    if connection.dialect != "postgres":  # there the row is read before the wait
        assert seen == ["blue"]


@pytest.mark.parametrize("shape", ["plain", "owner", "relation"])
async def test_lock_item_hands_every_write_the_row_as_it_is(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    shape: str,
) -> None:
    if database[1].dialect == "sqlite":
        pytest.skip("SQLite refuses a write it cannot queue")
    model: Any = Owned if shape == "owner" else Card
    options: dict[str, Any] = {}
    if shape == "owner":
        options = {"owner": "owner", "identity_key": str}
    if shape == "relation":
        options = {"scope": cards_of_ann()}

    class Counting(API):
        async def change(
            self, item: Any, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Any:
            await scoped.aupdate({"title": str(int(item.title) + 1)})
            return await model.filter(id=item.id).aget()

    declared = crud(
        model,
        path="/n",
        read=Titled,
        update=Patch,
        access=writer,
        lock_item=True,
        **options,
    )
    client = await mounted(pool, database, declared(Counting))
    if shape == "owner":
        row: Any = await Owned.acreate(owner="ann", title="0")
    else:
        row = await Card.acreate(title="0", account_id=(await account("ann")).id)
    calls = [send(client, "PATCH", f"/n/{row.id}") for _ in range(20)]
    replies = await asyncio.wait_for(asyncio.gather(*calls), 30)
    assert {reply.status for reply in replies} == {200}
    assert (await model.filter(id=row.id).aget()).title == "20"


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_a_row_that_leaves_the_scope_during_the_hook_is_not_written(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    method: str,
) -> None:
    url, connection = database
    if connection.dialect not in {"mysql", "mariadb"}:
        pytest.skip("only there is the scope checked again after the hook")
    other = await Database.connect(url, max_size=1, wait=0.5)

    async def hand_over(account_id: UUID) -> None:
        with use_database(other):
            await Account.filter(id=account_id).aupdate({"owner": "bob"})

    class Slow(API):
        async def change(
            self, item: Card, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Card:
            await hand_over(item.account_id)
            await scoped.aupdate(values)
            return item

        async def remove(self, item: Card, scoped: Any, caller: Any) -> bool:
            await hand_over(item.account_id)
            return bool(await scoped.adelete())

    declared = crud(
        Card,
        path="/s",
        read=Out,
        update=Patch,
        delete=True,
        access=writer,
        scope=cards_of_ann(),
    )
    client = await mounted(pool, database, declared(Slow))
    ann = await account("ann")
    card = await Card.acreate(title="old", account_id=ann.id)
    try:
        reply = await send(client, method, f"/s/{card.id}")
    finally:
        other.close()
    assert reply.status == 404, reply.body
    assert (await Card.filter(id=card.id).aget()).title == "old"


async def test_lock_item_hands_remove_the_row_as_it_is_after_the_wait(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    seen: list[str] = []

    class Removing(API):
        async def remove(self, item: Card, scoped: Any, caller: Any) -> bool:
            seen.append(item.title)
            return bool(await scoped.adelete())

    declared = crud(
        Card,
        path="/x",
        read=Out,
        delete=True,
        access=writer,
        scope=cards_of_ann(),
        lock_item=True,
    )
    client = await mounted(pool, database, declared(Removing))
    card = await Card.acreate(title="old", account_id=(await account("ann")).id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Card.filter(id=card.id).aupdate({"title": "new"})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        waiting = asyncio.create_task(send(client, "DELETE", f"/x/{card.id}"))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 204, reply.body
    assert seen == ["new"]


@pytest.mark.parametrize("after", ["delete_parent", "hand_over"])
async def test_a_remove_that_changes_the_parent_after_deleting_succeeds(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    after: str,
) -> None:
    class Cleaning(API):
        async def remove(self, item: Card, scoped: Any, caller: Any) -> bool:
            removed = bool(await scoped.adelete())
            parent = Account.filter(id=item.account_id)
            if after == "delete_parent":
                await parent.adelete()
            else:
                await parent.aupdate({"owner": "bob"})
            return removed

    declared = crud(
        Card, path="/s", read=Out, delete=True, access=writer, scope=cards_of_ann()
    )
    client = await mounted(pool, database, declared(Cleaning))
    card = await Card.acreate(title="old", account_id=(await account("ann")).id)
    reply = await send(client, "DELETE", f"/s/{card.id}")
    assert reply.status == 204, reply.body


class ChildOut(Schema):
    id: UUID
    title: str


async def test_a_model_hook_that_writes_the_parent_does_not_exhaust_the_reruns(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    _url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite refuses a write it cannot queue")
    declared = crud(
        Child,
        path="/c",
        read=ChildOut,
        update=Patch,
        access=writer,
        scope=RowScope.by_caller(Child, "account__owner"),
    )

    class Plain(API):
        pass

    client = await mounted(pool, database, declared(Plain))
    owner = await account("ann")
    rows = [await Child.acreate(title="old", account_id=owner.id) for _ in range(20)]
    for _ in range(4):
        calls = [send(client, "PATCH", f"/c/{row.id}") for row in rows]
        replies = await asyncio.wait_for(asyncio.gather(*calls), 30)
        assert {reply.status for reply in replies} == {200}


async def test_a_write_takes_no_lock_on_a_soft_deleted_related_row(
    pool: Pool,
    database: ShareKind,  # noqa: F811
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: it takes no row locks")

    class Binning(API):
        def get_queryset(self, caller: Any) -> Any:
            return Pinned.all().select_related("ticket")

    declared = crud(
        Pinned,
        path="/p",
        read=Titled,
        update=Patch,
        access=writer,
        scope=RowScope.by_caller(Pinned, "account__owner"),
        lock_item=True,
    )
    client = await mounted(pool, database, declared(Binning))
    owner = await account("ann")
    ticket = await Ticket.acreate(title="t", account_id=owner.id)
    row = await Pinned.acreate(title="old", account_id=owner.id, ticket_id=ticket.id)
    await Ticket.filter(id=ticket.id).aupdate({"deleted_at": datetime.now(UTC)})
    other = await Database.connect(url, max_size=1, wait=0.5)
    locked, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await QuerySet(Ticket).filter(id=ticket.id).for_update().aget()
                locked.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await locked.wait()
        reply = await asyncio.wait_for(send(client, "PATCH", f"/p/{row.id}"), 3)
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 200, reply.body


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
async def test_lock_item_keeps_a_write_by_key_off_a_row_that_changed_tenant(
    pool: Pool,
    database: ShareKind,  # noqa: F811
    method: str,
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")

    class ByKey(API):
        async def change(
            self, item: Card, scoped: Any, values: dict[str, Any], caller: Any
        ) -> Card:
            await Card.filter(id=item.id).aupdate(values)
            return await Card.filter(id=item.id).aget()

        async def remove(self, item: Card, scoped: Any, caller: Any) -> bool:
            return bool(await Card.filter(id=item.id).adelete())

    declared = crud(
        Card,
        path="/k",
        read=Out,
        update=Patch,
        delete=True,
        access=writer,
        scope=cards_of_ann(),
        lock_item=True,
    )
    client = await mounted(pool, database, declared(ByKey))
    ann, bob = await account("ann"), await account("bob")
    card = await Card.acreate(title="old", account_id=ann.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    written, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        with use_database(other):
            async with other.atomic():
                await Card.filter(id=card.id).aupdate({"account_id": bob.id})
                written.set()
                await release.wait()

    holder = asyncio.create_task(hold())
    try:
        await written.wait()
        waiting = asyncio.create_task(send(client, method, f"/k/{card.id}"))
        await asyncio.sleep(0.5)
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 404, reply.body
    assert (await Card.filter(id=card.id).aget()).title == "old"
