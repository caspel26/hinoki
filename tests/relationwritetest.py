"""Writes through a ``get_queryset`` (or admin ``queryset``) that crosses a
relation: they succeed inside it, refuse rows outside it, and a row that leaves
it while the write waits is not written."""
# ruff: noqa: ARG003, ARG004, ARG005 - the unused parameters are the hooks' signatures

import asyncio
import functools
import os
import sys
from collections.abc import AsyncIterator
from decimal import Decimal
from operator import attrgetter
from pathlib import Path
from typing import Any, ClassVar, cast
from uuid import UUID, uuid4

import pytest

from hinoki import API, UNSET, Access, Caller, Field, Hinoki, Schema, Unset, crud, http
from hinoki.admin import ModelAdmin
from hinoki.admin.site import guarded
from hinoki.admin.views import bulk_rows, lifecycle_bulk_write
from hinoki.auth import BearerAuth
from hinoki.db import Database, DatabaseModule, Deadlock
from hinoki.errors import (
    FieldError,
    LinkLimitExceeded,
    RegistrationError,
    UnknownLinkTarget,
)
from hinoki.orm import (
    ManyToMany,
    Model,
    OnDelete,
    Q,
    QuerySet,
    Related,
    SoftDeleteModel,
    current_database,
    field,
    foreign_key,
    many_to_many,
    migrator,
    use_database,
)
from hinoki.orm.migrations import plan
from hinoki.request import Request
from hinoki.resources import RowScope
from hinoki.routing import declared_at
from hinoki.rules import where
from tests.harness import Client, Pool

ANN = {"authorization": "Bearer ann"}
URLS = {
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL"),
}


class Region(Model, table="rw_regions"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    owner: str = field(max_length=20)


class Account(Model, table="rw_accounts"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    owner: str = field(max_length=20)
    region_id: UUID = foreign_key(Region, on_delete=OnDelete.CASCADE)
    region: ClassVar[Related[Region]]


class Label(Model, table="rw_labels"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    name: str = field(max_length=20)


class Card(Model, table="rw_cards"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    account: ClassVar[Related[Account]]
    labels: ClassVar[ManyToMany[Label]] = many_to_many(Label, ids_name="label_ids")


class Ticket(SoftDeleteModel, table="rw_tickets"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    account: ClassVar[Related[Account]]


class Folder(Model, table="rw_folders"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    account: ClassVar[Related[Account]]


class Board(Model, table="rw_boards"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    folders: ClassVar[ManyToMany[Folder]] = many_to_many(Folder, ids_name="folder_ids")


class Note(Model, table="rw_notes"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    folder_id: UUID = foreign_key(Folder, on_delete=OnDelete.CASCADE)


class Hooked(Model, table="rw_hooked"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    account: ClassVar[Related[Account]]

    def before_save(self) -> None:
        self.title = self.title.strip()


class Stamp(SoftDeleteModel, table="rw_stamps"):
    id: UUID = field(primary_key=True, default_factory=uuid4)


class Parcel(Model, table="rw_parcels"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    stamps: ClassVar[ManyToMany[Stamp]] = many_to_many(
        Stamp, ids_name="stamp_ids", max_items=1
    )


class Bag(Model, table="rw_bags"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    tags: list[str] = field(default_factory=list)


class Owned(Model, table="rw_owned"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    owner: str = field(max_length=20)
    title: str = field(max_length=40)


class Tagged(Model, table="rw_tagged"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    label_id: UUID = foreign_key(Label, on_delete=OnDelete.CASCADE)
    label: ClassVar[Related[Label]]


class Child(Model, table="rw_children"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    title: str = field(max_length=40)

    def before_save(self) -> None:  # as a counter on the parent would
        Account.filter(id=self.account_id).update({"owner": "ann"})


class Pinned(Model, table="rw_pinned"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    title: str = field(max_length=40)
    account_id: UUID = foreign_key(Account, on_delete=OnDelete.CASCADE)
    ticket_id: UUID = foreign_key(Ticket, on_delete=OnDelete.CASCADE)
    ticket: ClassVar[Related[Ticket]]


MODELS: list[type[Model]] = [
    Region,
    Account,
    Label,
    Card,
    *Card.__bridges__,
    Ticket,
    Folder,
    Board,
    *Board.__bridges__,
    Note,
    Hooked,
    Bag,
    Owned,
    Stamp,
    Tagged,
    Child,
    Pinned,
    Parcel,
    *Parcel.__bridges__,
]


class Out(Schema):
    id: UUID
    title: str


class Patch(Schema):
    title: str | Unset = UNSET


class Tokens(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        return Caller(id=token, user=token, permissions=frozenset())


writer = Access(auth=Tokens())


def resource(model: type[Model], path: str, base: type[API] | None = None) -> type[API]:
    declared = crud(
        model, path=path, read=Out, update=Patch, delete=True, access=writer
    )
    if base is None:
        return declared.api()
    return declared(base)


class OneHop(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
        return Card.filter(account__owner=caller.id)


class TwoHop(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
        return Card.filter(account__region__owner=caller.id)


class EitherQ(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
        return Card.filter(Q(account__owner=caller.id) | Q(title="shared"))


class Excluding(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
        return Card.all().exclude(account__owner="bob").filter(title__ne="")


class Tickets(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Ticket]:
        return Ticket.filter(account__owner=caller.id)


class Folders(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Folder]:
        return Folder.filter(account__owner=caller.id)


class HookedRows(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Hooked]:
        return Hooked.filter(account__owner=caller.id)

    @http.post("/{item_id}/rename", access=writer, atomic=True)
    async def rename(self, request: Request, item_id: UUID, caller: Caller[str]) -> Out:
        row = await Hooked.aget(id=item_id)
        await row.aupdate_within(
            await cast(Any, self).scoped_rows(caller), title="  renamed "
        )
        return Out(id=row.id, title=row.title)


class CustomHooks(API):
    def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
        return Card.filter(account__owner=caller.id)

    async def change(
        self, item: Card, scoped: QuerySet[Card], values: dict[str, Any], caller: Any
    ) -> Card:
        await scoped.aupdate({"title": f"custom {values['title']}"})
        return await Card.aget(id=item.id)

    async def remove(self, item: Card, scoped: QuerySet[Card], caller: Any) -> bool:
        return bool(await scoped.adelete())


RESOURCES = [
    resource(Card, "/one", OneHop),
    resource(Card, "/two", TwoHop),
    resource(Card, "/either", EitherQ),
    resource(Card, "/excluding", Excluding),
    resource(Card, "/custom", CustomHooks),
    resource(Ticket, "/tickets", Tickets),
    resource(Folder, "/folders", Folders),
    resource(Hooked, "/hooked", HookedRows),
]


async def drop_tables(connection: Database) -> None:
    quote = "`" if connection.dialect in {"mysql", "mariadb"} else '"'
    for model in [*reversed(MODELS)]:
        await connection.aexecute(
            f"DROP TABLE IF EXISTS {quote}{model.__table__}{quote}"
        )
    await connection.aexecute(f"DROP TABLE IF EXISTS {quote}hinoki_migrations{quote}")


@pytest.fixture(params=["sqlite", "postgres", "mysql", "mariadb"])
async def database(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[str, Database]]:
    kind = request.param
    if kind == "sqlite":
        url = f"sqlite://{tmp_path / 'rw.sqlite3'}"
    else:
        found = URLS[kind]
        if found is None:
            pytest.skip(f"the {kind} test database URL is not set")
        url = found
    connection = await Database.connect(url, max_size=2, wait=0.5)
    await drop_tables(connection)
    plan(MODELS, tmp_path, "initial", dialect=connection.dialect)
    await migrator.apply(connection, tmp_path)
    with use_database(connection):
        yield url, connection
    await drop_tables(connection)
    connection.close()


@pytest.fixture
async def client(pool: Pool, database: tuple[str, Database]) -> Client:
    app = Hinoki(include=RESOURCES)
    app.install(DatabaseModule(database[0], max_size=3))
    return await pool.start(app)


async def account(owner: str) -> Account:
    region = await Region.acreate(owner=owner)
    return await Account.acreate(owner=owner, region_id=region.id)


async def send(client: Client, method: str, path: str) -> Any:
    body = b'{"title": "new"}' if method == "PATCH" else b""
    return await client.request(
        method,
        path,
        body,
        content_type="application/json" if body else None,
        headers=ANN,
    )


ROWS: dict[str, type[Any]] = {
    "/one": Card,
    "/two": Card,
    "/either": Card,
    "/excluding": Card,
    "/tickets": Ticket,
    "/folders": Folder,
    "/hooked": Hooked,
}


@pytest.mark.parametrize("path", ROWS)
async def test_writes_inside_the_scope_succeed_and_outside_look_missing(
    client: Client, path: str
) -> None:
    model = ROWS[path]
    ann, bob = await account("ann"), await account("bob")
    mine = await model.acreate(title="mine", account_id=ann.id)
    theirs = await model.acreate(title="theirs", account_id=bob.id)
    if model is Folder:
        await Note.acreate(folder_id=mine.id)
        kept = await Note.acreate(folder_id=theirs.id)

    for method in ("PATCH", "DELETE"):
        refused = await send(client, method, f"{path}/{theirs.id}")
        assert refused.status == 404, (method, refused.body)
    assert (await model.aget(id=theirs.id)).title == "theirs"

    changed = await send(client, "PATCH", f"{path}/{mine.id}")
    assert (changed.status, changed.body["title"]) == (200, "new")
    removed = await send(client, "DELETE", f"{path}/{mine.id}")
    assert removed.status == 204, removed.body
    assert [row.id for row in await model.all()] == [theirs.id]
    if model is Folder:
        assert [note.id for note in await Note.all()] == [kept.id]


async def test_custom_change_and_remove_write_through_the_given_scope(
    client: Client,
) -> None:
    ann = await account("ann")
    mine = await Card.acreate(title="mine", account_id=ann.id)
    changed = await send(client, "PATCH", f"/custom/{mine.id}")
    assert (changed.status, changed.body["title"]) == (200, "custom new")
    assert (await send(client, "DELETE", f"/custom/{mine.id}")).status == 204
    assert await Card.all() == []


async def test_a_handwritten_action_saves_within_scoped_rows(client: Client) -> None:
    ann, bob = await account("ann"), await account("bob")
    mine = await Hooked.acreate(title="mine", account_id=ann.id)
    theirs = await Hooked.acreate(title="theirs", account_id=bob.id)
    renamed = await send(client, "POST", f"/hooked/{mine.id}/rename")
    assert (renamed.status, renamed.body["title"]) == (200, "renamed")
    refused = await send(client, "POST", f"/hooked/{theirs.id}/rename")
    assert refused.status == 404, refused.body
    assert (await Hooked.aget(id=theirs.id)).title == "theirs"


@pytest.mark.usefixtures("database")
async def test_a_to_many_filter_writes_one_row() -> None:
    ann = await account("ann")
    red, blue = await Label.acreate(name="red"), await Label.acreate(name="red")
    card = await Card.acreate(title="tagged", account_id=ann.id)
    other = await Card.acreate(title="plain", account_id=ann.id)
    await card.labels.aadd(red.id, blue.id)
    scope = Card.filter(labels__name="red")
    with pytest.raises(FieldError, match="cannot filter across a relation"):
        await scope.aupdate({"title": "bulk"})
    async with scope.filter(id=card.id).locked_for_write(card.id) as writable:
        await writable.aupdate({"title": "written"})
    with pytest.raises(Card.NotFound):
        async with scope.filter(id=other.id).locked_for_write(other.id):
            pass
    assert (await Card.aget(id=card.id)).title == "written"
    assert (await Card.aget(id=other.id)).title == "plain"


class CardAdmin(ModelAdmin[Card]):
    model = Card

    def queryset(self, principal: Caller[Any]) -> QuerySet[Card]:
        return Card.filter(account__owner=principal.id)


@pytest.mark.usefixtures("database")
async def test_admin_save_and_remove_respect_a_relation_queryset() -> None:
    ann, bob = await account("ann"), await account("bob")
    mine = await Card.acreate(title="mine", account_id=ann.id)
    theirs = await Card.acreate(title="theirs", account_id=bob.id)
    admin, caller = CardAdmin(), Caller(id="ann", user="ann")
    saved = await admin.save({"title": "new"}, caller, mine)
    assert saved.title == "new"
    with pytest.raises(Card.NotFound):
        await admin.save({"title": "stolen"}, caller, theirs)
    with pytest.raises(Card.NotFound):
        await admin.remove(theirs, caller)
    await admin.remove(mine, caller)
    assert [(c.id, c.title) for c in await Card.all()] == [(theirs.id, "theirs")]


@pytest.mark.parametrize(
    ("model", "method", "path"),
    [
        (Card, "PATCH", "/one/{}"),
        (Card, "DELETE", "/one/{}"),
        (Hooked, "POST", "/hooked/{}/rename"),
    ],
)
async def test_a_row_moved_out_while_the_write_waits_is_not_written(
    client: Client,
    database: tuple[str, Database],
    model: type[Any],
    method: str,
    path: str,
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    ann, bob = await account("ann"), await account("bob")
    card = await model.acreate(title="mine", account_id=ann.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    moved, release = asyncio.Event(), asyncio.Event()

    async def move() -> None:
        with use_database(other):
            async with other.atomic():
                await model.filter(id=card.id).aupdate({"account_id": bob.id})
                moved.set()
                await release.wait()

    holder = asyncio.create_task(move())
    try:
        await moved.wait()
        waiting = asyncio.create_task(send(client, method, path.format(card.id)))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        release.set()
        await holder
        reply = await waiting
    finally:
        release.set()
        await holder
        other.close()
    assert reply.status == 404, reply.body
    assert [(c.title, c.account_id) for c in await model.all()] == [("mine", bob.id)]


@pytest.mark.parametrize(
    ("hook", "body"),
    [
        ("get_queryset", lambda self: Card.all()),
        ("to_schema", lambda self: None),
        ("remove", lambda self, item, scoped: True),
        ("change", staticmethod(lambda item, scoped, values: item)),
    ],
)
def test_a_hook_with_the_wrong_parameters_is_refused(hook: str, body: Any) -> None:
    base = type("Wrong", (API,), {hook: body})
    with pytest.raises(RegistrationError, match=f"Wrong.* is called as {hook}|{hook}"):
        resource(Card, "/wrong", base)


def test_hooks_may_take_defaults_and_star_arguments() -> None:
    class Loose(API):
        def get_queryset(self, *args: Any) -> QuerySet[Card]:
            return Card.all()

        @classmethod
        def change(cls, *args: Any, extra: int = 0) -> None:
            return None

        @staticmethod
        def remove(item: Any, scoped: Any, caller: Any, extra: int = 0) -> bool:
            return True

    resource(Card, "/loose", Loose)


@pytest.mark.parametrize("method", ["PATCH", "DELETE", "rename"])
async def test_a_membership_removed_after_the_first_read_is_honoured(
    pool: Pool, database: tuple[str, Database], method: str
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    other = await Database.connect(url, max_size=1, wait=0.5)

    class Members(API):
        async def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
            await Label.all()  # an earlier read: MySQL takes its snapshot here
            with use_database(other):
                bridge = Card.__bridges__[0]
                await bridge.filter(label_id__ne=uuid4()).adelete()
            return Card.filter(labels__name=caller.id)

        @http.post("/{item_id}/rename", access=writer, atomic=True)
        async def rename(
            self, request: Request, item_id: UUID, caller: Caller[str]
        ) -> Out:
            row = await Card.aget(id=item_id)
            await row.aupdate_within(
                await cast(Any, self).scoped_rows(caller), title="renamed"
            )
            return Out(id=row.id, title=row.title)

    app = Hinoki(include=[resource(Card, "/member", Members)])
    app.install(DatabaseModule(url, max_size=3))
    client = await pool.start(app)
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)
    await card.labels.aadd((await Label.acreate(name="ann")).id)
    try:
        path = f"/member/{card.id}"
        if method == "rename":
            reply = await send(client, "POST", f"{path}/rename")
        else:
            reply = await send(client, method, path)
    finally:
        other.close()
    assert reply.status == 404, reply.body
    assert [c.title for c in await Card.all()] == ["mine"]


async def test_hooks_may_read_the_scoped_query_with_its_loading_and_order(
    pool: Pool, database: tuple[str, Database]
) -> None:
    class Reading(API):
        def get_queryset(self, caller: Caller[str]) -> QuerySet[Card]:
            return (
                Card.filter(account__owner=caller.id)
                .select_related("account")
                .order_by("account__owner")
            )

        async def change(
            self,
            item: Card,
            scoped: QuerySet[Card],
            values: dict[str, Any],
            caller: Any,
        ) -> Card:
            row = await scoped.afirst()
            assert row is not None
            await Card.filter(id=row.id).aupdate({"title": row.account.owner})
            return await Card.aget(id=row.id)

    app = Hinoki(include=[resource(Card, "/reading", Reading)])
    app.install(DatabaseModule(database[0], max_size=3))
    client = await pool.start(app)
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)
    reply = await send(client, "PATCH", f"/reading/{card.id}")
    assert (reply.status, reply.body["title"]) == (200, "ann")


@pytest.mark.usefixtures("database")
async def test_admin_restore_and_hard_delete_with_a_relation_queryset() -> None:
    with pytest.raises(Card.NotFound):
        async with Card.filter(account__owner="ann").locked_for_write(uuid4()):
            pass
    ann = await account("ann")
    ticket = await Ticket.acreate(title="mine", account_id=ann.id)
    scope = Ticket.filter(account__owner="ann")
    await Ticket.filter(id=ticket.id).adelete()
    deleted = scope.deleted_instead().filter(id=ticket.id)
    async with deleted.locked_for_write(ticket.id) as writable:
        assert await writable.arestore() == 1
    await Ticket.filter(id=ticket.id).adelete()
    async with deleted.locked_for_write(ticket.id) as writable:
        assert await writable.ahard_delete() == 1
    assert await Ticket.with_deleted() == []


class Balance(Model, table="rw_balances"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    amount: Decimal = field(constraints=Field(max_digits=8, decimal_places=2))


class Entry(Model, table="rw_entries"):
    id: UUID = field(primary_key=True, default_factory=uuid4)
    balance_id: UUID = foreign_key(Balance, on_delete=OnDelete.CASCADE)


async def test_a_write_refuses_what_sqlite_cannot_compare(tmp_path: Path) -> None:
    connection = await Database.connect(f"sqlite://{tmp_path / 'd.sqlite3'}")
    try:
        plan([Balance, Entry], tmp_path, "initial", dialect=connection.dialect)
        await migrator.apply(connection, tmp_path)
        with use_database(connection):
            query = Entry.filter(balance__amount__gt=Decimal(10))
            with pytest.raises(FieldError):
                async with query.locked_for_write(uuid4()):
                    pass
    finally:
        connection.close()


def test_a_method_no_action_calls_is_not_a_hook() -> None:
    class ReadOnly(API):
        def remove(self, request: Any) -> None:
            return None

        def store(self) -> None:
            return None

    crud(Card, path="/read", read=Out, access=writer)(ReadOnly)


def test_a_hook_may_be_a_callable_that_does_not_bind() -> None:
    class Shaped(API):
        to_schema = attrgetter("id")

    resource(Card, "/shaped", Shaped)


async def test_admin_bulk_action_skips_a_row_that_left_the_queryset(
    database: tuple[str, Database],
) -> None:
    ann, bob = await account("ann"), await account("bob")
    ticket = await Ticket.acreate(title="mine", account_id=ann.id)
    await Ticket.filter(id=ticket.id).adelete()
    await Ticket.with_deleted().filter(id=ticket.id).aupdate({"account_id": bob.id})

    class Entry:
        model = Ticket

        def deleted_scope(self, principal: Any) -> QuerySet[Ticket]:
            return Ticket.filter(account__owner="ann").deleted_instead()

    caller = Caller(id="ann", user="ann")
    await lifecycle_bulk_write(cast(Any, Entry()), [ticket], caller, "hard-delete")
    assert [row.id for row in await Ticket.with_deleted()] == [ticket.id]


def test_a_hook_that_states_no_signature_is_left_alone() -> None:
    class Silent:
        __signature__ = "none"

        def __call__(self, *args: Any) -> None:
            return None

    class Opaque(API):
        to_schema = Silent()

    resource(Card, "/opaque", Opaque)


def test_a_hook_behind_an_adapting_decorator_is_accepted() -> None:
    def with_suffix(function: Any) -> Any:
        @functools.wraps(function)
        def inner(self: Any, caller: Any) -> Any:
            return function(self, caller, "suffix")

        return inner

    class Decorated(API):
        @with_suffix
        def get_queryset(self, caller: Any, suffix: str) -> QuerySet[Card]:
            return Card.all()

    resource(Card, "/decorated", Decorated)


def test_get_queryset_is_checked_even_when_only_handwritten_actions_call_it() -> None:
    class Handwritten(API):
        def get_queryset(self) -> QuerySet[Card]:
            return Card.all()

    declared = crud(
        Card,
        path="/handwritten",
        read=Out,
        access=writer,
        omit=("list", "retrieve"),
    )
    with pytest.raises(RegistrationError, match="get_queryset is called as"):
        declared(Handwritten)


def owned_cards(owner: str) -> QuerySet[Card]:
    scope: RowScope[Card, Any] = RowScope.by_caller(Card, "account__owner")
    return scope.for_caller(Caller(id=owner, user=owner))


@pytest.mark.parametrize("write", ["delete", "update", "save", "add", "key"])
async def test_a_relation_scope_is_read_as_committed_after_the_first_read(
    database: tuple[str, Database], write: str
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)
    folder = await Folder.acreate(title="mine", account_id=ann.id)
    await Note.acreate(folder_id=folder.id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    folders: RowScope[Folder, Any] = RowScope.by_caller(Folder, "account__owner")
    caller = Caller(id="ann", user="ann")
    assert await folders.target_in_scope(ann.id, caller)
    try:
        async with connection.atomic():
            await Account.all()  # MySQL and MariaDB take the snapshot here
            with use_database(other):
                await Account.filter(id=ann.id).aupdate({"owner": "bob"})
            if write == "delete":  # a python on_delete: select, then delete by key
                assert await folders.for_caller(caller).adelete() == 0
            elif write == "update":
                assert await owned_cards("ann").aupdate({"title": "x"}) == []
            elif write == "save":
                with pytest.raises(Card.NotFound):
                    await card.aupdate_within(owned_cards("ann"), title="x")
            elif write == "add":
                assert not await folders.target_in_scope(ann.id, caller)
            elif connection.dialect == "postgres":
                assert not await owned_cards("ann").filter(id=card.id).aexists()
            else:
                with pytest.raises(Card.NotFound):
                    await owned_cards("ann").filter(id=card.id).lock_for_write(card.id)
    finally:
        other.close()
    assert [c.title for c in await Card.all()] == ["mine"]
    assert len(await Folder.all()) == 1
    assert len(await Note.all()) == 1


async def test_a_locked_row_is_read_as_committed_after_the_first_read(
    database: tuple[str, Database],
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    card = await Card.acreate(title="old", account_id=(await account("ann")).id)
    other = await Database.connect(url, max_size=1, wait=0.5)
    try:
        async with connection.atomic():
            await Card.all()
            with use_database(other):
                await Card.filter(id=card.id).aupdate({"title": "new"})
            locked = await Card.filter(id=card.id).for_update().aget()
    finally:
        other.close()
    assert locked.title == "new"


async def test_a_deadlock_has_its_own_error(database: tuple[str, Database]) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer")
    first, second = await account("ann"), await account("bob")
    other = await Database.connect(url, max_size=1, wait=5)
    held = asyncio.Event()

    async def lock(key: UUID) -> None:
        await Account.filter(id=key).for_update().aget()

    async def hold_and_wait(
        database: Database, mine: UUID, theirs: UUID, ready: asyncio.Event
    ) -> None:
        with use_database(database):
            async with database.atomic():
                await lock(mine)
                ready.set()
                await held.wait()
                await lock(theirs)

    one, two = asyncio.Event(), asyncio.Event()
    tasks = [
        asyncio.create_task(hold_and_wait(connection, first.id, second.id, one)),
        asyncio.create_task(hold_and_wait(other, second.id, first.id, two)),
    ]
    try:
        await one.wait()
        await two.wait()
        held.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        other.close()
    assert [type(r) for r in results if r is not None] == [Deadlock]


async def test_a_link_target_is_read_as_committed_after_the_first_read(
    database: tuple[str, Database],
) -> None:
    url, connection = database
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: nobody can write in the window")
    ann = await account("ann")
    folder = await Folder.acreate(title="mine", account_id=ann.id)
    board = await Board.acreate()
    scope: RowScope[Folder, Any] = RowScope.by_caller(Folder, "account__owner")
    other = await Database.connect(url, max_size=1, wait=0.5)
    try:
        async with connection.atomic():
            await Account.all()
            with use_database(other):
                await Account.filter(id=ann.id).aupdate({"owner": "bob"})
            targets = scope.for_caller(Caller(id="ann", user="ann"))
            with pytest.raises(UnknownLinkTarget):
                await board.folders.write("set", (folder.id,), targets)
    finally:
        other.close()
    assert await board.folders.acount() == 0


def test_a_rule_reports_a_generated_action_where_crud_was_written() -> None:
    line = sys._getframe().f_lineno + 1
    generated = crud(Card, path="/located", read=Out, access=writer).api()
    for route in generated.routes():
        assert declared_at(route.handler).endswith(f"relationwritetest.py:{line}")
        assert where(route.handler).endswith(f"relationwritetest.py:{line}")


ShareKind = tuple[str, Database]


def cards_of_ann() -> RowScope[Card, Any]:
    return RowScope.by_caller(Card, "account__owner")


def skip_without_row_locks(connection: Database) -> None:
    if connection.dialect == "sqlite":
        pytest.skip("SQLite has a single writer: it takes no row locks")


async def test_checking_one_parent_does_not_block_another_check(
    database: ShareKind,
) -> None:
    url, connection = database
    if connection.dialect not in {"mysql", "mariadb"}:
        pytest.skip("only MySQL and MariaDB check a parent with a locking read")
    ann = await account("ann")
    scope = cards_of_ann()
    caller = Caller(id="ann", user="ann")
    other = await Database.connect(url, max_size=1, wait=5)

    async def check_elsewhere() -> bool:
        with use_database(other):
            async with other.atomic():
                return await scope.target_in_scope(ann.id, caller)

    try:
        async with connection.atomic():
            assert await scope.target_in_scope(ann.id, caller)
            assert await asyncio.wait_for(check_elsewhere(), 3)
    finally:
        other.close()


async def test_rows_moving_both_ways_between_parents_do_not_deadlock(
    pool: Pool, database: ShareKind
) -> None:
    class Moving(Schema):
        account_id: UUID | Unset = UNSET

    declared = crud(
        Card,
        path="/moving",
        read=Out,
        update=Moving,
        access=writer,
        scope=cards_of_ann(),
    )
    app = Hinoki(include=[declared.api()])
    app.install(DatabaseModule(database[0], max_size=8))
    client = await pool.start(app)
    first, second = await account("ann"), await account("ann")
    moves = []
    for number in range(20):
        here, there = (first, second) if number % 2 else (second, first)
        card = await Card.acreate(title="mine", account_id=here.id)
        moves.append((card.id, there.id))

    replies = await asyncio.gather(
        *(
            client.request(
                "PATCH",
                f"/moving/{card}",
                f'{{"account_id": "{parent}"}}'.encode(),
                content_type="application/json",
                headers=ANN,
            )
            for card, parent in moves
        )
    )
    assert {reply.status for reply in replies} == {200}


async def test_writes_to_one_row_of_a_relation_scope_do_not_deadlock(
    pool: Pool, database: ShareKind
) -> None:
    declared = crud(
        Card,
        path="/same",
        read=Out,
        update=Patch,
        access=writer,
        scope=cards_of_ann(),
    )
    app = Hinoki(include=[declared.api()])
    app.install(DatabaseModule(database[0], max_size=8))
    client = await pool.start(app)
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)
    replies = await asyncio.gather(
        *(send(client, "PATCH", f"/same/{card.id}") for _ in range(20))
    )
    assert {reply.status for reply in replies} == {200}


async def test_admin_bulk_rows_refuses_a_row_that_left_after_the_first_read(
    database: ShareKind,
) -> None:
    url, connection = database
    skip_without_row_locks(connection)
    ann = await account("ann")
    card = await Card.acreate(title="mine", account_id=ann.id)

    class Entry:
        model = Card
        bulk_actions: ClassVar[list[Any]] = []

        def active_scope(self, principal: Any) -> QuerySet[Card]:
            return owned_cards("ann")

        def can(self, *args: Any) -> bool:
            return True

    class Site:
        principal = Caller(id="ann", user="ann")
        state = None

    other = await Database.connect(url, max_size=1, wait=0.5)
    try:
        async with connection.atomic():
            await Account.all()
            with use_database(other):
                await Account.filter(id=ann.id).aupdate({"owner": "bob"})
            found = await bulk_rows(
                cast(Any, Site()), cast(Any, Entry()), [str(card.id)], "mark"
            )
    finally:
        other.close()
    assert not found


@pytest.mark.usefixtures("database")
async def test_an_admin_form_does_not_swallow_a_deadlock() -> None:
    async def lose() -> None:
        raise Deadlock("deadlock")

    with pytest.raises(Deadlock):
        await guarded(lose())


def test_a_current_read_keeps_the_limit_and_offset() -> None:
    query = owned_cards("ann").limit(2).offset(1)
    sql, params = query.compile_current("mysql")
    assert sql.endswith(" LIMIT ? OFFSET ? FOR UPDATE")
    assert params[-2:] == [2, 1]


async def test_a_link_limit_counts_a_target_restored_after_the_first_read(
    database: ShareKind,
) -> None:
    url, connection = database
    skip_without_row_locks(connection)
    parcel = await Parcel.acreate()
    first, second = await Stamp.acreate(), await Stamp.acreate()
    await parcel.stamps.aadd(first.id)
    await Stamp.filter(id=first.id).adelete()
    other = await Database.connect(url, max_size=1, wait=0.5)
    try:
        async with connection.atomic():
            await Stamp.all()
            with use_database(other):
                await Stamp.only_deleted().filter(id=first.id).arestore()
            if connection.dialect == "postgres":
                await Stamp.all()
            with pytest.raises(LinkLimitExceeded):
                await parcel.stamps.aadd(second.id)
    finally:
        other.close()


@pytest.mark.usefixtures("database")
async def test_a_scoped_many_to_many_query_can_be_narrowed_again_and_written() -> None:
    ann = await account("ann")
    red = await Label.acreate(name="red")
    card = await Card.acreate(title="tagged", account_id=ann.id)
    await card.labels.aadd(red.id)
    scope = Card.filter(labels__name="red")
    async with scope.filter(id=card.id).locked_for_write(card.id) as writable:
        await card.aupdate_within(writable.filter(labels__id=red.id), title="written")
    assert (await Card.aget(id=card.id)).title == "written"


class Named(Schema):
    title: str
    account_id: UUID


def parent_updating(path: str, calls: list[UUID]) -> type[API]:
    class Counting(API):
        async def store(self, values: dict[str, Any], caller: Any) -> Card:
            item = await Card.acreate(**values)
            current_database().after_commit(functools.partial(calls.append, item.id))
            await Account.filter(id=item.account_id).aupdate({"owner": "ann"})
            return item

        async def change(
            self,
            item: Card,
            scoped: QuerySet[Card],
            values: dict[str, Any],
            caller: Any,
        ) -> Card:
            await scoped.aupdate(values)
            current_database().after_commit(functools.partial(calls.append, item.id))
            await Account.filter(id=item.account_id).aupdate({"owner": "ann"})
            return await Card.aget(id=item.id)

    return crud(
        Card,
        path=path,
        read=Out,
        create=Named,
        update=Patch,
        access=writer,
        scope=cards_of_ann(),
    )(Counting)


@pytest.mark.parametrize("method", ["PATCH", "POST"])
async def test_a_hook_that_writes_the_parent_survives_concurrency(
    pool: Pool, database: ShareKind, method: str
) -> None:
    calls: list[UUID] = []
    app = Hinoki(include=[parent_updating("/counting", calls)])
    app.install(DatabaseModule(database[0], max_size=8))
    client = await pool.start(app)
    ann = await account("ann")
    for _ in range(3):
        cards = [await Card.acreate(title="mine", account_id=ann.id) for _ in range(20)]
        calls.clear()

        async def write(card: Card) -> Any:
            if method == "PATCH":
                return await send(client, "PATCH", f"/counting/{card.id}")
            body = f'{{"title": "made", "account_id": "{ann.id}"}}'.encode()
            return await client.request(
                "POST",
                "/counting",
                body,
                content_type="application/json",
                headers=ANN,
            )

        replies = await asyncio.gather(*(write(card) for card in cards))
        assert {reply.status for reply in replies} <= {200, 201}
        assert len(calls) == len(set(calls)) == 20


async def test_a_write_that_keeps_deadlocking_gives_up(
    pool: Pool, database: ShareKind
) -> None:
    tries: list[int] = []

    class Losing(API):
        async def remove(self, item: Card, scoped: QuerySet[Card], caller: Any) -> bool:
            tries.append(1)
            raise Deadlock("deadlock")

    app = Hinoki(include=[resource(Card, "/losing", Losing)])
    app.install(DatabaseModule(database[0], max_size=3))
    client = await pool.start(app)
    card = await Card.acreate(title="mine", account_id=(await account("ann")).id)
    assert (await send(client, "DELETE", f"/losing/{card.id}")).status == 500
    assert len(tries) == 5
    assert await Card.all().acount() == 1
