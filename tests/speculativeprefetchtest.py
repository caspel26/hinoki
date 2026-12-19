"""Primary-key projected reads that pipeline their prefetches (PostgreSQL only)."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import ClassVar

import pytest

from hinoki import Schema, core
from hinoki.db import Database
from hinoki.orm import (
    ManyToMany,
    Model,
    OnDelete,
    QuerySet,
    field,
    foreign_key,
    many_to_many,
    use_database,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.orm.projection import _owner_hint, compile_projection_plan

URL = os.environ.get("HINOKI_TEST_DATABASE_URL")

needs_postgres = pytest.mark.skipif(
    not URL, reason="HINOKI_TEST_DATABASE_URL is not set"
)


class SpecLabel(Model, table="sp_labels"):
    id: int = field(primary_key=True)
    name: str


class SpecPost(Model, table="sp_posts"):
    id: int = field(primary_key=True)
    title: str
    labels: ClassVar[ManyToMany[SpecLabel]] = many_to_many(
        SpecLabel, table="sp_post_labels", related_name="posts"
    )


class SpecRemark(Model, table="sp_remarks"):
    id: int = field(primary_key=True)
    body: str
    post_id: int | None = foreign_key(
        SpecPost, on_delete=OnDelete.CASCADE, related_name="remarks"
    )


class LabelOut(Schema):
    id: int
    name: str


class RemarkOut(Schema):
    id: int
    body: str


class PostBoth(Schema):
    id: int
    title: str
    labels: list[LabelOut]
    remarks: list[RemarkOut]


class PostLabels(Schema):
    id: int
    title: str
    labels: list[LabelOut]


MODELS: tuple[type[Model], ...] = (
    SpecLabel,
    SpecPost,
    SpecRemark,
    *SpecPost.__bridges__,
)


@pytest.fixture
async def db() -> AsyncIterator[Database]:
    assert URL
    database = await Database.connect(URL)
    try:
        for model in reversed(MODELS):
            await database.aexecute(f'DROP TABLE IF EXISTS "{model.__table__}" CASCADE')
        for model in MODELS:
            sql = create_table_sql(
                model.__table__, table_state(model), database.dialect
            )
            await database.aexecute(sql)
        with use_database(database):
            label = await SpecLabel.acreate(id=1, name="rust")
            for post_id in (1, 2):
                post = await SpecPost.acreate(id=post_id, title=f"post-{post_id}")
                await post.labels.aadd(label)
                await SpecRemark.acreate(id=post_id, body="ok", post_id=post_id)
            await SpecPost.acreate(id=3, title="bare")
            yield database
    finally:
        database.close()


def _query(**filters: object) -> QuerySet[SpecPost]:
    return SpecPost.filter(**filters).prefetch_related("labels", "remarks")


async def _plain(db: Database, post_id: int) -> bytes:
    """The same read without a hint: the sequential path."""
    query = _query(id=post_id)
    plan = compile_projection_plan(query, PostBoth, "postgres")
    assert plan is not None
    sql, params = query.limit(2).compile(dialect="postgres")
    result = await db.fetch_projected_one(sql, params, plan)
    assert type(result) is core._ProjectedRows
    return core.encode_json(result)


@needs_postgres
async def test_pk_read_matches_the_sequential_path(db: Database) -> None:
    for post_id in (1, 2, 3):
        item = await _query(id=post_id).aget_as(PostBoth)
        assert core.encode_json(item) == await _plain(db, post_id)


@needs_postgres
async def test_pk_read_with_one_prefetch(db: Database) -> None:
    item = await SpecPost.filter(id=1).prefetch_related("labels").aget_as(PostLabels)
    assert [label.name for label in item.labels] == ["rust"]


@needs_postgres
async def test_missing_pk_and_excluding_filter_report_not_found(
    db: Database,
) -> None:
    with pytest.raises(SpecPost.NotFound):
        await _query(id=999).aget_as(PostBoth)
    with pytest.raises(SpecPost.NotFound):
        await _query(id=1, title="post-2").aget_as(PostBoth)
    assert await _query(id=1, title="post-2").aget_or_none_as(PostBoth) is None


@needs_postgres
async def test_a_wrong_hint_never_decides_the_result(db: Database) -> None:
    query = _query(id=1)
    plan = compile_projection_plan(query, PostBoth, "postgres")
    assert plan is not None
    sql, params = query.limit(2).compile(dialect="postgres")
    engine = db
    expected = await engine.fetch_projected_one(sql, params, plan)
    for wrong in (2, 999, "1", "x"):
        result = await engine.fetch_projected_one(sql, params, plan, wrong)
        assert type(result) is core._ProjectedRows
        assert core.encode_json(result) == core.encode_json(expected)


def test_owner_hint_only_reads_a_single_primary_key_equality() -> None:
    assert _owner_hint(_query(id=7)) == 7
    assert _owner_hint(_query(id=7, title="x")) == 7
    assert _owner_hint(_query(id__in=[1, 2])) is None
    assert _owner_hint(_query(title="x")) is None
    assert _owner_hint(_query(id=True)) is None


@needs_postgres
async def test_several_rows_with_a_hint_still_report_multiple(db: Database) -> None:
    query = SpecPost.filter(id=1).prefetch_related("labels", "remarks")
    plan = compile_projection_plan(query, PostBoth, "postgres")
    assert plan is not None
    sql = 'SELECT * FROM "sp_posts" ORDER BY "id"'
    assert await db.fetch_projected_one(sql, [], plan, 1) == "multiple"
