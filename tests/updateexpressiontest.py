"""``F("column") + n`` and ``- n`` in queryset and primary-key updates."""

import asyncio
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hinoki import Hinoki, events, http
from hinoki.db import Database, DatabaseError, DatabaseModule
from hinoki.errors import FieldError, ModelValidationError
from hinoki.orm import F, Model, field
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.orm.queryset import write_statement
from hinoki.testing import ASGIClient
from tests.lockingsupport import (
    BACKENDS,
    OLD,
    STAMP,
    Counter,
    Post,
    backend_url,
    prepared,
)

MAX_I64 = (1 << 63) - 1


@pytest.fixture(params=BACKENDS)
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return backend_url(request.param, tmp_path)


@pytest.fixture
async def db(url: str) -> AsyncIterator[Database]:
    async for database in prepared(url):
        await Post.acreate(id=1, score=10, stock=5, ratio=1.5, rank=None)
        await Post.acreate(id=2, score=20, stock=1, ratio=2.0, rank=3)
        yield database


async def stored(key: int = 1) -> Post:
    return await Post.aget(id=key)


async def test_the_database_computes_the_new_value(db: Database) -> None:
    rows = await Post.filter(id=1).aupdate(
        {"score": F("score") + 5, "ratio": F("ratio") - 0.5, "title": "x"}
    )
    assert (rows[0].score, rows[0].ratio, rows[0].title) == (15, 1.0, "x")
    one = await Post.aupdate(id=1, score=1 + F("score"), ratio=F("ratio") + 2)
    assert (one.score, one.ratio) == (16, 3.0)
    count = await Post.aupdate_where(
        {"score__gt": 0}, {"score": F("score") - 1}, returning=False
    )
    assert count == 2
    assert [row.score for row in await Post.all()] == [15, 19]


async def test_a_column_may_read_another(db: Database) -> None:
    rows = await Post.filter(id=2).aupdate(
        {"score": F("rank") + 1, "ratio": F("other_ratio") + 0.25}
    )
    assert (rows[0].score, rows[0].ratio) == (4, 0.25)


async def test_null_stays_null(db: Database) -> None:
    rows = await Post.filter(id=1).aupdate({"rank": F("rank") + 1})
    assert rows[0].rank is None


async def test_filters_guard_the_same_statement(db: Database) -> None:
    taken = await Post.filter(id=2, stock__gte=3).aupdate({"stock": F("stock") - 3})
    assert taken == []
    assert await Post.exclude(id=1).aupdate({"stock": F("stock") - 1}) != []
    assert (await stored(2)).stock == 0


async def test_a_primary_key_update_of_a_missing_row(db: Database) -> None:
    with pytest.raises(Post.NotFound):
        await Post.aupdate(id=99, stock=F("stock") + 1)
    assert await Post.aupdate(id=99, stock=F("stock") + 1, returning=False) == 0


@pytest.mark.parametrize("returning", [True, False])
async def test_field_checks_run_on_the_new_rows(db: Database, returning: bool) -> None:
    query = Post.all().filter(id__in=[1, 2])
    with pytest.raises(ModelValidationError) as failure:
        await query.aupdate({"stock": F("stock") - 2}, returning=returning)
    assert [(d.path, d.code) for d in failure.value.details] == [("stock", "ge")]
    assert [row.stock for row in await Post.all()] == [5, 1]
    written = await query.aupdate({"stock": F("stock") - 1}, returning=returning)
    assert written == 2 if not returning else len(written) == 2  # type: ignore[arg-type]
    assert [row.stock for row in await Post.all()] == [4, 0]


async def refused_decrement() -> None:
    await Post.filter(id=1).aupdate({"stock": F("stock") - 100})


async def test_a_refused_update_keeps_the_outer_transaction(db: Database) -> None:
    async with db.atomic():
        await Post.filter(id=1).aupdate({"title": "kept"})
        with pytest.raises(ModelValidationError):
            await refused_decrement()
        assert (await stored()).stock == 5
    assert ((await stored()).title, (await stored()).stock) == ("kept", 5)


async def test_a_task_that_cannot_nest_is_refused_before_writing(
    db: Database,
) -> None:
    async with db.atomic():
        with pytest.raises(DatabaseError, match="cannot open one"):
            await asyncio.create_task(refused_decrement())
        child = Post.filter(id=1).aupdate({"ratio": F("ratio") + 1})
        # An unchecked column needs no savepoint, except an int on SQLite.
        assert await asyncio.create_task(child)
    assert (await stored()).stock == 5


class Spender(Model, table="lk_spenders"):
    id: int = field(primary_key=True)

    def before_save(self) -> None:
        Post.update(id=1, stock=F("stock") - 1)  # a checked column: a savepoint


async def test_a_hook_of_a_task_that_cannot_nest_is_not_lent_the_transaction(
    db: Database,
) -> None:
    await db.aexecute("DROP TABLE IF EXISTS lk_spenders")
    await db.aexecute(
        create_table_sql("lk_spenders", table_state(Spender, db.dialect), db.dialect)
    )
    try:
        async with db.atomic():
            await Spender.acreate(id=1)  # the owner's hook is lent it
            with pytest.raises(DatabaseError, match="cannot open one"):
                await asyncio.create_task(Spender.acreate(id=2))
            assert (await stored()).stock == 4
        await asyncio.create_task(Spender.acreate(id=3))  # no open transaction
        assert (await stored()).stock == 3
    finally:
        await db.aexecute("DROP TABLE lk_spenders")


async def test_timestamps_and_status_tracking(db: Database) -> None:
    await Counter.acreate(id=1, updated_at=OLD)
    seen: list[object] = []
    handlers = events.Handlers()

    @handlers.after_commit(events.Updated)
    async def record(event: events.Updated[Any]) -> None:
        seen.append(event.subject)

    with events.use(events.EventBus([handlers])):
        rows = await Counter.filter(id=1).aupdate({"score": F("score") + 0})
        assert (rows[0].score_changed_at, rows[0].updated_at) == (STAMP, STAMP)
        assert seen == []
        await rows[0].aupdate_from(score=7)  # the control: this write does emit
    assert seen == [Counter]


async def test_a_status_stamp_reaches_a_direct_write_statement(db: Database) -> None:
    sql, params = write_statement(
        Counter,
        "update",
        [],
        [("id", "eq", [1])],
        returning=False,
        dialect=db.dialect,
        offsets={"score": F("score") + 1},
    )
    assert "score_changed_at" in sql
    assert params == [STAMP, 1, 1]


@pytest.mark.parametrize(
    ("dialect", "clause"),
    [
        ("postgres", '"stock" = "stock" - $1 WHERE "id" = $2 RETURNING'),
        ("sqlite", '"stock" = "stock" - ?1 WHERE "id" = ?2 RETURNING'),
        ("mysql", "`stock` = `stock` - ? WHERE `id` = ?"),
    ],
)
def test_compiled_updates(dialect: str, clause: str) -> None:
    sql, params = write_statement(
        Post,
        "update",
        [],
        [("id", "eq", [7])],
        returning=True,
        dialect=dialect,
        offsets={"stock": F("stock") - 2},
    )
    assert clause in sql
    assert params == [2, 7]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"score": F("score")}, "needs \\+ or - an amount"),
        ({"score": F("missing") + 1}, "has no field"),
        ({"missing": F("score") + 1}, "has no field"),
        ({"score": F("ratio") + 1}, "same type"),
        ({"title": F("title") + 1}, "same type"),
        ({"level": F("level") + 1}, "same type"),
        ({"score": F("level") + 1}, "same type"),
        ({"id": F("id") + 1}, "primary key"),
        ({"score": F("id") + 1}, "primary key"),
        ({"author_id": F("author_id") + 1}, "foreign key"),
        ({"score": F("rank") + 1, "rank": 2}, "also writes"),
        ({"score": F("rank") + 1, "rank": F("rank") + 1}, "also writes"),
        ({"score": F("score") + 1.5}, "not an amount"),
        ({"score": F("score") + Decimal("1")}, "not an amount"),
        ({"score": F("score") + 2**63}, "not an amount"),
        ({"ratio": F("ratio") + Decimal("1")}, "not an amount"),
        ({"ratio": F("ratio") + float("inf")}, "not an amount"),
        ({"ratio": F("ratio") + 10**400}, "not an amount"),
        ({"price": F("price") + 1.5}, "not an amount"),
        ({"price": F("price") + Decimal("NaN")}, "not an amount"),
        ({"price": F("price") + Decimal("0.001")}, "not an amount"),
    ],
)
async def test_refused_expressions(
    db: Database, values: dict[str, Any], message: str
) -> None:
    with pytest.raises(FieldError, match=message):
        await Post.filter(id=1).aupdate(values)
    assert (await stored()).score == 10


@pytest.mark.parametrize(
    "expression",
    [
        lambda: F("n") + True,
        lambda: True + F("n"),
        lambda: F("n") - False,
        lambda: F("n") + "1",  # type: ignore[operator]
        lambda: 1 - F("n"),  # type: ignore[operator]
        lambda: F("a") + F("b"),  # type: ignore[operator]
        lambda: F("a") - F("b"),  # type: ignore[operator]
        lambda: (F("a") + 1) + 1,  # type: ignore[operator]
    ],
)
def test_other_arithmetic_is_a_type_error(expression: Any) -> None:
    with pytest.raises(TypeError):
        expression()


async def test_decimal_arithmetic_needs_a_server(db: Database) -> None:
    change = Post.filter(id=1).aupdate(
        {"price": F("price") + Decimal("1.25"), "cost": F("cost") - 2}
    )
    if db.dialect == "sqlite":
        with pytest.raises(FieldError, match="stored as text"):
            await change
        return
    rows = await change
    assert (rows[0].price, rows[0].cost) == (Decimal("1.25"), Decimal("-2"))


async def assign_expression(post: Post) -> None:
    post.score = F("score") + 1  # type: ignore[assignment]
    await post.asave()


async def test_an_instance_never_holds_an_expression(db: Database) -> None:
    refusal = "not to an instance"
    with pytest.raises(FieldError, match=refusal):
        await assign_expression(await stored())
    with pytest.raises(FieldError, match=refusal):
        await Post.acreate(id=3, score=F("score") + 1)
    with pytest.raises(FieldError, match=refusal):
        await Post.abulk_create([{"id": 3, "stock": F("stock")}])
    with pytest.raises(FieldError, match=refusal):
        await (await stored()).aupdate_within(Post.filter(id=1), stock=F("stock") - 1)
    row = await stored()
    row.score = F("score") + 1  # type: ignore[assignment]
    with pytest.raises(FieldError, match=refusal):
        await Post.abulk_update([row])
    assert await Post.all().acount() == 2


async def test_an_integer_that_overflows_changes_nothing(db: Database) -> None:
    await Post.filter(id=1).aupdate({"score": MAX_I64})
    with pytest.raises(DatabaseError) as failure:
        await Post.filter(id=1).aupdate({"score": F("score") + 1})
    assert failure.value.sqlstate == "22003"
    assert (await stored()).score == MAX_I64
    assert (await Post.filter(id=1).aupdate({"rank": F("rank") + 1}))[0].rank is None


@http.post("/take/{item}", atomic=True)
async def take(item: int, amount: int) -> dict[str, int]:
    rows = await Post.filter(id=item).aupdate(
        {"stock": F("stock") - amount, "ratio": F("ratio") + 1.0}
    )
    return {"stock": rows[0].stock}


@http.post("/careful/{item}", atomic=True)
async def careful(item: int, amount: int) -> dict[str, int]:
    await Post.filter(id=item).aupdate({"title": "seen"})
    try:
        await Post.aupdate(id=item, stock=F("stock") - amount)
    except ModelValidationError:
        return {"stock": (await Post.aget(id=item)).stock}
    return {"stock": -1}


@http.post("/sync/{item}", atomic=True)
def sync_take(item: int, amount: int, how: str) -> dict[str, int]:
    values = {"stock": F("stock") - amount}
    Post.filter(id=item).update({"title": "seen"})
    try:
        if how == "query":
            Post.filter(id=item).update(values, returning=False)
        elif how == "where":
            Post.update_where({"id": item}, values)
        else:
            Post.update(id=item, **values)
    except ModelValidationError:
        return {"stock": Post.get(id=item).stock}
    return {"stock": -1}


def app_for(url: str) -> Hinoki:
    return Hinoki(modules=[DatabaseModule(url)], include=[take, careful, sync_take])


async def test_atomic_routes_roll_back_only_the_refused_update(
    db: Database, url: str
) -> None:
    async with ASGIClient(app_for(url)) as client:
        assert (await client.post("/take/1", query="amount=1")).body == {"stock": 4}
        assert (await client.post("/take/1", query="amount=9")).status == 422
        assert (await client.post("/careful/1", query="amount=9")).body == {"stock": 4}
        for how in ("query", "where", "model"):
            answer = await client.post("/sync/2", query=f"amount=9&how={how}")
            assert (answer.status, answer.body) == (200, {"stock": 1}), how
    first, second = await stored(1), await stored(2)
    assert (first.title, first.stock) == ("seen", 4)
    assert (second.title, second.stock) == ("seen", 1)


@http.post("/open")
def open_write() -> dict[str, int]:
    Post.update(id=1, stock=F("stock") + 1)
    return {"stock": Post.get(id=1).stock}


async def test_sync_writes_without_a_transaction(db: Database, url: str) -> None:
    app = Hinoki(modules=[DatabaseModule(url)], include=[open_write])
    async with ASGIClient(app) as client:
        assert (await client.post("/open")).body == {"stock": 6}
