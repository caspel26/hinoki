"""Models and disposable databases shared by the row lock, update expression
and ``exclude`` tests."""

import enum
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, ClassVar

import pytest

from hinoki import Field, Schema
from hinoki.db import Database
from hinoki.orm import (
    ManyToMany,
    Model,
    OnDelete,
    field,
    foreign_key,
    many_to_many,
    ordered_by,
    timestamps,
    track_status,
    use_database,
)
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.orm.relations import Related
from hinoki.utils import utc_now

POSTGRES = os.environ.get("HINOKI_TEST_DATABASE_URL")
MYSQL = os.environ.get("HINOKI_TEST_MYSQL_URL")
MARIADB = os.environ.get("HINOKI_TEST_MARIADB_URL")
needs_postgres = pytest.mark.skipif(
    POSTGRES is None, reason="HINOKI_TEST_DATABASE_URL is not set"
)
STAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
OLD = datetime(2020, 1, 1, tzinfo=UTC)


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Author(Model, table="lk_authors"):
    id: int = field(primary_key=True)
    country: str


@ordered_by("id")
class Post(Model, table="lk_posts"):
    id: int = field(primary_key=True)
    author_id: int | None = foreign_key(
        Author, on_delete=OnDelete.SET_NULL, default=None, related_name="posts"
    )
    title: str = "t"
    state: str | None = None
    rank: int | None = None
    score: int = 0
    stock: Annotated[int, Field(ge=0, le=1000)] = 0
    ratio: float = 0.0
    other_ratio: float = 0.0
    price: Annotated[Decimal, Field(max_digits=8, decimal_places=2)] = Decimal("0")
    cost: Decimal = Decimal("0")
    level: Level = Level.LOW
    author: ClassVar[Related[Author | None]]


class Tag(Model, table="lk_tags"):
    id: int = field(primary_key=True)
    name: str


class Tagged(Model, table="lk_tagged"):
    id: int = field(primary_key=True)
    tags: ClassVar[ManyToMany[Tag]] = many_to_many(Tag)


@track_status("score", changed_at="score_changed_at", clock=lambda: STAMP)
@timestamps(clock=lambda: STAMP)
class Counter(Model, table="lk_counters"):
    id: int = field(primary_key=True)
    score: int = 0
    score_changed_at: datetime = field(default_factory=lambda: OLD)
    updated_at: datetime = field(default_factory=utc_now)


class PostOut(Schema):
    id: int
    title: str


TABLES: tuple[type[Model], ...] = (Author, Post, Counter)


async def drop_tables(database: Database) -> None:
    for model in reversed(TABLES):
        await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")


async def create_tables(database: Database) -> None:
    await drop_tables(database)
    for model in TABLES:
        state = table_state(model, database.dialect)
        await database.aexecute(
            create_table_sql(model.__table__, state, database.dialect)
        )


async def prepared(url: str, max_size: int = 4) -> AsyncIterator[Database]:
    """A database with fresh tables, current for the test."""
    database = await Database.connect(url, max_size=max_size)
    try:
        await create_tables(database)
        with use_database(database):
            yield database
        await drop_tables(database)
    finally:
        database.close()


def backend_url(name: str, tmp_path: Path) -> str:
    if name == "sqlite":
        return f"sqlite://{tmp_path / 'locking.sqlite3'}"
    assert POSTGRES is not None
    return POSTGRES


BACKENDS = ("sqlite", pytest.param("postgres", marks=needs_postgres))
