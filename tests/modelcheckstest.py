"""``@db.check``: the declaration, its migration and what the database refuses."""

import json
import os
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from hinoki import db as models
from hinoki.db import CheckViolation, Database
from hinoki.errors import MigrationError, RegistrationError
from hinoki.orm import (
    Model,
    OnDelete,
    field,
    foreign_key,
    migrator,
    pk,
    use_database,
)
from hinoki.orm.migrations import plan, state_of

URLS = {
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL"),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL"),
}


@models.check("low", "<=", "high", name="ck_mc_range")
@models.check("low", "!=", "other", name="ck_mc_differs")
class Range(Model, table="mc_ranges"):
    id: int = pk(default=1)
    low: int | None = None
    high: int | None = None
    other: int = -1


TABLES = ["mc_ranges", "hinoki_migrations"]


async def drop_tables(database: Database) -> None:
    quote = "`" if database.dialect in {"mysql", "mariadb"} else '"'
    for table in TABLES:
        await database.aexecute(f"DROP TABLE IF EXISTS {quote}{table}{quote}")


@pytest.fixture(params=["sqlite", "postgres", "mysql", "mariadb"])
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    url: str | None = f"sqlite://{tmp_path / 'checks.sqlite3'}"
    if request.param != "sqlite":
        url = URLS[request.param]
    if url is None:
        pytest.skip(f"the {request.param} test database URL is not set")
    database = await Database.connect(url, max_size=1)
    if request.param != "sqlite":
        await drop_tables(database)
    plan([Range], tmp_path, "initial", dialect=database.dialect)
    await migrator.apply(database, tmp_path)
    with use_database(database):
        yield database
    if request.param != "sqlite":
        await drop_tables(database)
    database.close()


async def test_every_write_path_is_checked(db: Database) -> None:
    await Range.acreate(low=1, high=2)
    await Range.acreate(id=2)  # NULL passes, as in SQL
    with pytest.raises(CheckViolation):
        await Range.acreate(id=3, low=3, high=2)
    with pytest.raises(CheckViolation):
        await Range.filter(id=1).aupdate({"low": 9})
    with pytest.raises(CheckViolation):
        await Range.filter(id=1).aupdate({"other": 1})


def test_the_state_lists_checks_only_where_declared() -> None:
    class Plain(Model, table="mc_plain"):
        id: int = pk(default=1)

    tables = state_of([Range, Plain])["tables"]
    assert tables["mc_ranges"]["checks"] == {
        "ck_mc_range": ["low", "<=", "high"],
        "ck_mc_differs": ["low", "!=", "other"],
    }
    assert "checks" not in tables["mc_plain"]


@pytest.mark.parametrize(
    ("arguments", "name", "message"),
    [
        (("low", "like", "high"), "ck", "not one of"),
        (("low", "<", "missing"), "ck", "distinct columns"),
        (("low", "<", "low"), "ck", "distinct columns"),
        (("low", "<", "sealed"), "ck", "encrypted"),
        (("low", "<", "high"), "bad name", "identifier"),
    ],
)
def test_a_bad_check_is_refused(
    arguments: tuple[str, str, str], name: str, message: str
) -> None:
    class Sealed(Model, table="mc_sealed"):
        id: int = pk(default=1)
        low: int = 0
        high: int = 0
        sealed: str = field(encrypted=True, default="")

    with pytest.raises(RegistrationError, match=message):
        models.check(*arguments, name=name)(Sealed)


def test_names_are_not_repeated_or_inherited() -> None:
    class Base(Model, abstract=True):
        low: int = 0
        high: int = 0

    with pytest.raises(RegistrationError, match="abstract"):
        models.check("low", "<", "high", name="ck_mc_base")(Base)

    with pytest.raises(RegistrationError, match="twice"):

        @models.check("low", "<", "high", name="ck_mc_twice")
        @models.check("low", "<=", "high", name="CK_MC_TWICE")
        class Twice(Base, table="mc_twice"):
            id: int = pk(default=1)

    @models.check("low", "<", "high", name="ck_mc_range")
    class Other(Base, table="mc_other"):
        id: int = pk(default=1)

    with pytest.raises(MigrationError, match="already used"):
        state_of([Range, Other])


def revised(*, checked: bool) -> type[Model]:
    class Revised(Model, table="mc_revised"):
        id: int = pk(default=1)
        low: int = 0
        high: int = 0

    if checked:
        models.check("low", "<=", "high", name="ck_mc_revised")(Revised)
    return Revised


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "mariadb"])
def test_changing_a_check_is_left_to_the_author(tmp_path: Path, dialect: str) -> None:
    plan([revised(checked=False)], tmp_path, "initial", dialect=dialect)
    with pytest.raises(MigrationError, match="check constraints"):
        plan([revised(checked=True)], tmp_path, "add", dialect=dialect)


async def test_sqlite_rebuilds_keep_the_check(tmp_path: Path) -> None:
    database = await Database.connect(f"sqlite://{tmp_path / 'r.sqlite3'}", max_size=1)
    plan([revised(checked=False)], tmp_path, "initial", dialect="sqlite")
    plan(
        [revised(checked=True)],
        tmp_path,
        "add",
        dialect="sqlite",
        allow_destructive=True,
    )

    @models.check("low", "<=", "high", name="ck_mc_revised")
    class Widened(Model, table="mc_revised"):
        id: int = pk(default=1)
        low: int = 0
        high: int = 0
        note: str = field(unique=True, default="")  # forces another rebuild

    plan([Widened], tmp_path, "widen", dialect="sqlite", allow_destructive=True)
    await migrator.apply(database, tmp_path)
    with use_database(database), pytest.raises(CheckViolation):
        await Widened.acreate(low=2, high=1)
    database.close()


class Parent(Model, table="mc_parent"):
    id: int = pk(default=1)


def checked(
    left: object, right: object, *, on_delete: OnDelete | None = None
) -> type[Model]:
    name = "left" if on_delete is None else "left_id"
    body: dict[str, object] = {"id": pk(default=1), "right": field(default=None)}
    hints: dict[str, object] = {"id": int, name: left, "right": right}
    body[name] = (
        field(default=None)
        if on_delete is None
        else foreign_key(Parent, on_delete=on_delete, default=None)
    )
    model = type(
        "Typed",
        (Model,),
        {"__annotations__": hints, "__module__": __name__, **body},
        table="mc_typed",
    )
    models.check(name, "<=", "right", name="ck_mc_typed")(model)
    return model


@pytest.mark.parametrize(
    ("left", "right", "dialect", "message"),
    [
        (Decimal, Decimal, "sqlite", "Decimal"),
        (dict[str, int], dict[str, int], "postgres", "JSON"),
        (str, int, "sqlite", "different types"),
    ],
)
def test_columns_the_database_would_compare_wrongly_are_refused(
    tmp_path: Path, left: object, right: object, dialect: str, message: str
) -> None:
    with pytest.raises(MigrationError, match=message):
        plan([checked(left, right)], tmp_path, "initial", dialect=dialect)


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_a_set_null_key_cannot_be_checked_on_mysql(
    tmp_path: Path, dialect: str
) -> None:
    model = checked(int | None, int | None, on_delete=OnDelete.SET_NULL)
    with pytest.raises(MigrationError, match="SET NULL"):
        plan([Parent, model], tmp_path, "initial", dialect=dialect)


def test_an_empty_checks_entry_is_no_change(tmp_path: Path) -> None:
    first = plan([revised(checked=False)], tmp_path, "initial", dialect="postgres")
    assert first.path is not None
    state_file = first.path.with_name(first.path.stem + ".state.json")
    state = json.loads(state_file.read_text())
    state["tables"]["mc_revised"]["checks"] = {}
    state_file.write_text(json.dumps(state))
    assert (
        plan([revised(checked=False)], tmp_path, "next", dialect="postgres").path
        is None
    )
