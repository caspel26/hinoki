"""``QuerySet.exclude`` and the ``__not_in`` lookup."""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from hinoki.db import Database
from hinoki.errors import FieldError, RegistrationError
from hinoki.orm import (
    Model,
    OnDelete,
    QuerySet,
    field,
    foreign_key,
    soft_delete,
    use_database,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.orm.queryset import Filter, _filter_signature, refuse_unsupported_columns
from hinoki.pagination import PageParams
from hinoki.schema import JsonValue
from tests.lockingsupport import (
    BACKENDS,
    Author,
    Post,
    Tagged,
    backend_url,
    prepared,
)


class Parent(Model, table="lk_parents"):
    id: int = field(primary_key=True)


class Offspring(Model, table="lk_offspring"):
    id: int = field(primary_key=True)
    parent_id: int = foreign_key(Parent, on_delete=OnDelete.CASCADE, enforce="python")


@soft_delete()
class Draft(Model, table="lk_drafts"):
    id: int = field(primary_key=True)
    kind: str
    deleted_at: datetime | None = None


class Document(Model, table="lk_documents"):
    id: int = field(primary_key=True)
    payload: JsonValue
    extra: JsonValue | None = None


EXTRA: tuple[type[Model], ...] = (Parent, Offspring, Draft, Document)


@pytest.fixture(params=BACKENDS)
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    async for database in prepared(backend_url(request.param, tmp_path)):
        for model in reversed(EXTRA):
            await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")
        for model in EXTRA:
            state = table_state(model, database.dialect)
            await database.aexecute(
                create_table_sql(model.__table__, state, database.dialect)
            )
        yield database
        for model in reversed(EXTRA):
            await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")


async def seed() -> None:
    await Author.acreate(id=1, country="IT")
    await Author.acreate(id=2, country="FR")
    await Post.acreate(id=1, author_id=1, title="alpha", state="open", rank=1)
    await Post.acreate(id=2, author_id=2, title="beta", state="closed", rank=2)
    await Post.acreate(id=3, author_id=None, title="gamma", state=None, rank=None)
    await Post.acreate(id=4, author_id=1, title="alphabet", state="closed", rank=None)


async def ids(query: Any) -> set[int]:
    return {row.id for row in await query}


CONDITIONS: list[dict[str, Any]] = [
    {"state": "closed"},
    {"state": None},
    {"state__ne": "closed"},
    {"state__ne": None},
    {"rank__gt": 1},
    {"rank__in": [1, 2]},
    {"rank__in": [None, 1]},
    {"rank__in": []},
    {"rank__not_in": [1]},
    {"rank__not_in": []},
    {"rank__isnull": True},
    {"title__contains": "alpha"},
    {"state__contains": "clos"},
    {"state": "closed", "rank": 2},
    {"author__country": "IT"},
    {"author__country__ne": "IT", "title__contains": "a"},
]


@pytest.mark.parametrize("condition", CONDITIONS, ids=repr)
async def test_exclude_is_the_complement_of_filter(
    db: Database, condition: dict[str, Any]
) -> None:
    await seed()
    kept = await ids(Post.filter(**condition))
    rest = await ids(Post.exclude(**condition))
    assert kept | rest == {1, 2, 3, 4}
    assert not kept & rest


async def test_null_rows_and_missing_relations_stay(db: Database) -> None:
    await seed()
    assert await ids(Post.exclude(state="closed")) == {1, 3}
    assert await ids(Post.exclude(author__country="IT")) == {2, 3}
    assert await ids(Post.filter(rank__gt=0).exclude(state="closed")) == {1}


async def test_one_call_negates_together_and_chains_negate_apart(
    db: Database,
) -> None:
    await seed()
    assert await ids(Post.exclude(state="closed", rank=2)) == {1, 3, 4}
    assert await ids(Post.all().exclude(state="closed").exclude(rank=1)) == {3}
    query = Post.all()
    assert query.exclude() is query


async def test_not_in_follows_sql(db: Database) -> None:
    await seed()
    assert await ids(Post.filter(rank__not_in=[1])) == {2}
    assert await ids(Post.filter(rank__not_in=[])) == {1, 2, 3, 4}
    assert await ids(Post.filter(rank__not_in=(r for r in (1, 2)))) == set()
    assert await ids(Post.filter(author__country__not_in=["IT"])) == {2}
    assert await ids(Post.filter(rank__not_in=list(range(20)))) == set()
    assert await ids(Post.exclude(id__in=[])) == {1, 2, 3, 4}


@pytest.mark.parametrize(
    ("condition", "message"),
    [
        ({"rank__not_in": [1, None]}, "NOT IN with NULL matches no row"),
        ({"rank__not_in": "12"}, "needs a list of values"),
        ({"rank__not_in": None}, "cannot compare with None"),
        ({"missing": 1}, "has no field"),
        ({"missing__not_in": [1]}, "has no field"),
    ],
)
def test_refused_conditions(condition: dict[str, Any], message: str) -> None:
    with pytest.raises(FieldError, match=message):
        Post.filter(**condition)
    with pytest.raises(FieldError, match=message):
        Post.exclude(**condition)


def test_exclude_does_not_cross_many_to_many_or_reverse_relations() -> None:
    with pytest.raises(FieldError, match="many-to-many relation 'tags'"):
        Tagged.exclude(id=1, tags__name="x")
    with pytest.raises(FieldError, match="many-to-many relation 'tags'"):
        Tagged.exclude(tags=1)
    with pytest.raises(FieldError, match="reverse relation"):
        Author.exclude(posts__id=1)


async def test_exclude_counts_and_pages(db: Database) -> None:
    await seed()
    query = Post.exclude(author__country="IT")
    assert await query.acount() == 2
    page = await query.apaginate(PageParams(1, 1))
    assert (page.total, [row.id for row in page.items]) == (2, [2])


async def test_exclude_writes_touch_only_the_complement(db: Database) -> None:
    await seed()
    changed = await Post.exclude(state="closed").aupdate({"score": 7})
    assert {row.id for row in changed} == {1, 3}
    assert await ids(Post.filter(score=7)) == {1, 3}
    assert await Post.exclude(state="closed").adelete() == 2
    assert await ids(Post.all()) == {2, 4}
    with pytest.raises(FieldError, match="across a relation"):
        await Post.exclude(author__country="IT").adelete()


async def test_exclude_soft_deletes_restores_and_removes(db: Database) -> None:
    for key, kind in enumerate(("keep", "drop", "drop"), 1):
        await Draft.acreate(id=key, kind=kind)
    assert await Draft.exclude(kind="keep").adelete() == 2
    assert await ids(Draft.all()) == {1}
    assert await Draft.only_deleted().exclude(id=3).arestore() == 1
    assert await ids(Draft.all()) == {1, 2}
    assert await Draft.with_deleted().exclude(kind="keep").ahard_delete() == 2
    assert await ids(Draft.with_deleted()) == {1}


async def test_a_python_cascade_follows_the_excluded_set(db: Database) -> None:
    for key in (1, 2):
        await Parent.acreate(id=key)
        await Offspring.acreate(id=key, parent_id=key)
    async with db.atomic():
        assert await Parent.exclude(id=1).adelete() == 1
    assert await ids(Parent.all()) == {1}
    assert await ids(Offspring.all()) == {1}


async def test_json_values_compare_in_excluded_groups(db: Database) -> None:
    for key, value in enumerate(("a", 5, None), 1):
        await Document.acreate(id=key, payload=value, extra=value)
    assert await ids(Document.exclude(payload="a")) == {2, 3}
    assert await ids(Document.filter(payload__not_in=["a", None])) == {2}
    assert await ids(Document.filter(extra__not_in=["a"])) == {2}
    assert await ids(Document.exclude(extra="a")) == {2, 3}


def test_json_values_refuse_null_members_and_mysql_comparisons() -> None:
    with pytest.raises(FieldError, match="NOT IN with NULL"):
        Document.filter(extra__not_in=[None])
    for column in ("payload", "extra"):
        with pytest.raises(FieldError, match="cannot compare with None"):
            Document.filter(**{f"{column}__not_in": None})
    for query in (Document.filter(payload__not_in=[1]), Document.exclude(payload=1)):
        with pytest.raises(FieldError, match="only __isnull is supported"):
            refuse_unsupported_columns(Document, query.filters, (), "mysql")


def test_sqlite_decimal_rules_reach_into_excluded_groups() -> None:
    with pytest.raises(FieldError, match="stored as text on SQLite"):
        Post.exclude(price__gt=Decimal("1")).compile(dialect="sqlite")
    Post.exclude(price=Decimal("1")).compile(dialect="sqlite")
    Post.filter(price__not_in=[Decimal("1")]).compile(dialect="sqlite")
    Post.exclude(price__gt=Decimal("1")).compile(dialect="postgres")


def test_compiled_sql_per_dialect() -> None:
    query = Post.exclude(state="closed", rank=2)
    for dialect, clause in (
        ("postgres", '("state" = $1 AND "rank" = $2) IS NOT TRUE'),
        ("sqlite", '("state" = ?1 AND "rank" = ?2) IS NOT TRUE'),
        ("mysql", "(`state` = ? AND `rank` = ?) IS NOT TRUE"),
    ):
        sql, params = query.compile(dialect=dialect)
        assert clause in sql
        assert params == ["closed", 2]


def test_excluded_groups_are_not_cached_and_not_in_is_cached_by_arity() -> None:
    assert _filter_signature(Post.exclude(rank=1).filters) is None
    assert _filter_signature(Post.filter(rank__not_in=[1, 2]).filters) == (
        ("rank", "not_in", 2),
    )
    assert _filter_signature(Post.filter(rank__not_in=range(9)).filters) is None
    first = Post.filter(rank__not_in=[1, 2]).compile()
    again = Post.filter(rank__not_in=[3, 4]).compile()
    assert first[0] == again[0]
    assert again[1] == [3, 4]
    assert "IN ($1, $2)" in Post.filter(rank__in=[1, 2]).compile()[0]
    assert "NOT IN" not in Post.filter(rank__in=[1, 2]).compile()[0]


def test_the_binding_allows_nested_groups_up_to_depth_limit() -> None:
    inner = ("", "not", [("rank", "eq", [1])])
    query = Post.all().derive(filters=(("", "not", [inner]),))
    sql, params = query.compile(dialect="postgres")
    assert "IS NOT TRUE" in sql
    assert params == [1]

    deep: Filter = ("rank", "eq", [1])
    for _ in range(17):
        deep = ("", "not", [deep])
    with pytest.raises(ValueError, match="depth"):
        Post.all().derive(filters=(deep,)).compile(dialect="postgres")


def test_the_binding_refuses_a_column_on_a_group() -> None:
    group = ("rank", "not", [("rank", "eq", [1])])
    query = Post.all().derive(filters=(group,))
    with pytest.raises(ValueError, match="takes no column"):
        query.compile(dialect="postgres")


EVERY_ROW: list[Callable[[], QuerySet[Post]]] = [
    lambda: Post.filter(id__not_in=[]),
    lambda: Post.exclude(id__in=[]),
    lambda: Post.exclude(rank__in=[None]),
    lambda: Post.exclude(id__in=[], state="open"),
    lambda: Post.exclude(state="open", id__in=()),
    lambda: Post.exclude(id__in=[]).exclude(rank__in=[]),
    lambda: Post.filter(id__not_in=[]).exclude(id__in=[]),
]


async def everything() -> list[tuple[int, str | None]]:
    return [(row.id, row.title) for row in await Post.all().order_by("id")]


@pytest.mark.parametrize("scope", EVERY_ROW)
async def test_a_condition_matching_every_row_does_not_license_a_write(
    db: Database, scope: Callable[[], QuerySet[Post]]
) -> None:
    await seed()
    before = await everything()
    assert await ids(scope()) == {1, 2, 3, 4}  # reads are unchanged
    writes: list[tuple[str, Callable[[], Awaitable[object]]]] = [
        ("aupdate needs filters", lambda: scope().aupdate({"title": "x"})),
        ("adelete needs", lambda: scope().adelete()),
        ("ahard_delete needs", lambda: scope().ahard_delete()),
    ]
    for message, write in writes:
        with pytest.raises(FieldError, match=message):
            await write()
    assert await everything() == before


async def test_model_level_writes_refuse_an_empty_exclusion(db: Database) -> None:
    await seed()
    before = await everything()
    with pytest.raises(FieldError, match="aupdate needs filters"):
        await Post.aupdate_where({"id__not_in": []}, {"title": "x"})
    with pytest.raises(FieldError, match="adelete needs"):
        await Post.adelete(id__not_in=[])
    assert await everything() == before


async def test_soft_deleted_scopes_refuse_an_empty_exclusion(db: Database) -> None:
    await Draft.acreate(id=1, kind="a")
    await Draft.acreate(id=2, kind="b")
    await Draft.adelete(id=2)
    for write, message in (
        (Draft.exclude(id__in=[]).adelete, "adelete needs"),
        (Draft.only_deleted().exclude(id__in=[]).arestore, "arestore needs"),
        (Draft.with_deleted().filter(id__not_in=[]).ahard_delete, "ahard_delete"),
        (Draft.only_deleted().filter(id__not_in=[]).arestore, "arestore needs"),
    ):
        with pytest.raises(FieldError, match=message):
            await write()
    assert (await Draft.all().acount(), await Draft.with_deleted().acount()) == (1, 2)


async def test_a_real_condition_beside_one_matching_every_row_writes(
    db: Database,
) -> None:
    await seed()
    scope = Post.filter(id=1).exclude(id__in=[])
    assert len(await scope.aupdate({"title": "x"})) == 1
    # NOT (id IN (1) AND state = 'open') still narrows: one member can match.
    assert await Post.exclude(id__in=[1], state="open").adelete() == 3
    assert await Post.filter(rank__not_in=[], id=1).adelete() == 1


def test_a_column_cannot_shadow_exclude() -> None:
    with pytest.raises(RegistrationError, match="collide with Model attributes"):

        class Clash(Model, table="lk_clash"):
            id: int = field(primary_key=True)
            exclude: str = ""  # type: ignore[assignment]


async def test_exclude_reads_the_current_database(tmp_path: Path) -> None:
    database = await Database.connect(f"sqlite://{tmp_path / 'one.sqlite3'}")
    try:
        state = table_state(Author, "sqlite")
        await database.aexecute(create_table_sql("lk_authors", state, "sqlite"))
        with use_database(database):
            await Author.acreate(id=1, country="IT")
            assert await Author.exclude(country="IT").acount() == 0
    finally:
        database.close()
