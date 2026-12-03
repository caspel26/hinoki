"""What a strict application writes around ``Model`` writes and generic helpers
type-checks; the lines with an ignore are real errors and must stay errors."""

from typing import Any, assert_type
from uuid import UUID, uuid4

from hinoki import Schema
from hinoki.orm import Model, QuerySet, field


class Keyed(Model, abstract=True):
    id: UUID = field(primary_key=True, default_factory=uuid4)


class Ticket(Keyed, table="tickets"):
    title: str = field(max_length=40)


class TicketIn(Schema):
    title: str


async def inserted(
    text: dict[str, str], mixed: dict[str, object], loose: dict[str, Any]
) -> None:
    assert_type(await Ticket.acreate(**text), Ticket)
    assert_type(await Ticket.acreate(**mixed), Ticket)
    assert_type(await Ticket.acreate(**loose), Ticket)
    assert_type(await Ticket.acreate(TicketIn(title="a"), **text), Ticket)
    assert_type(await Ticket.acreate(title="a", returning=False), Ticket)
    assert_type(Ticket.create(**text), Ticket)
    assert_type(Ticket.create(**mixed), Ticket)
    assert_type(Ticket.create(title="a", returning=False), Ticket)


async def updated(
    key: UUID, text: dict[str, str], mixed: dict[str, object], loose: dict[str, Any]
) -> None:
    # The dictionary type is accepted; it could hold `returning`, so the result
    # is the row or the row count until the call says which.
    await Ticket.aupdate(**text)
    Ticket.update(**text)
    assert_type(await Ticket.aupdate(**text), Ticket | int)
    assert_type(await Ticket.aupdate(**mixed), Ticket | int)
    assert_type(Ticket.update(**text), Ticket | int)
    assert_type(Ticket.update(**mixed), Ticket | int)
    assert_type(await Ticket.aupdate(returning=True, **text), Ticket)
    assert_type(await Ticket.aupdate(returning=True, **mixed), Ticket)
    assert_type(Ticket.update(returning=True, **text), Ticket)
    assert_type(Ticket.update(returning=True, **mixed), Ticket)
    # A `returning` that is not a bool, or one hidden in the dictionary, never
    # claims the row.
    assert_type(await Ticket.aupdate(id=key, returning=None), Ticket | int)
    assert_type(Ticket.update(id=key, returning=None), Ticket | int)
    hidden: dict[str, object] = {"id": key, "returning": False}
    assert_type(await Ticket.aupdate(**hidden), Ticket | int)
    wrong: Ticket = await Ticket.aupdate(id=key, returning=None)  # type: ignore[assignment]
    print(wrong)
    assert_type(await Ticket.aupdate(id=key, title="a"), Ticket)
    assert_type(await Ticket.aupdate(id=key, returning=True), Ticket)
    assert_type(await Ticket.aupdate(id=key, returning=False), int)
    assert_type(Ticket.update(id=key, returning=False), int)
    # A dict[str, Any] could hold `returning`: say which result is wanted.
    assert_type(await Ticket.aupdate(**loose), Any)
    assert_type(await Ticket.aupdate(returning=True, **loose), Ticket)
    assert_type(Ticket.update(returning=True, **loose), Ticket)


class Repository[M: Keyed]:
    """A generic helper bound to a base that declares the key it reads."""

    def __init__(self, model: type[M]) -> None:
        self.model = model

    def query(self) -> QuerySet[M]:
        return self.model.all()

    async def add(self, **values: Any) -> M:
        return await self.model.acreate(**values)

    async def change(self, **values: Any) -> M:
        return await self.model.aupdate(returning=True, **values)

    async def keys(self) -> list[UUID]:
        return [row.id for row in await self.query()]

    def keys_now(self) -> list[UUID]:
        return [row.id for row in self.query().list()]


def how_many[M: Keyed](query: QuerySet[M]) -> int:
    return len(query.list())


def fixed(query: QuerySet[Keyed]) -> None: ...


def helpers(tickets: QuerySet[Ticket]) -> None:
    how_many(tickets)
    how_many(Ticket.filter(title="a"))
    # A ``QuerySet`` is invariant: a helper takes a type variable instead.
    fixed(tickets)  # type: ignore[arg-type]
    for _ in tickets:  # type: ignore[attr-defined]
        pass
    for row in tickets.list():
        assert_type(row, Ticket)


def unkeyed(row: Model) -> None:
    print(row.id)  # type: ignore[attr-defined]


class Unbounded[T]:
    query: QuerySet[T]  # type: ignore[type-var]
