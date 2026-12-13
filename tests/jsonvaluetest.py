"""``JsonValue``: any JSON value in a Model column and a ``Schema`` field."""

import enum
import json
import os
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, date
from pathlib import Path
from typing import Any, cast

import pytest

from hinoki import Field, Hinoki, Schema, core, http, mail
from hinoki.admin.forms import fields_for, plain_control
from hinoki.cache import HashRecord, MemoryCache, use_cache
from hinoki.db import Database, DatabaseError, DatabaseModule
from hinoki.errors import (
    DestructiveMigration,
    FieldError,
    ModelValidationError,
    RegistrationError,
    ValidationError,
)
from hinoki.filters import Eq, FilterSet
from hinoki.orm import (
    Model,
    OnDelete,
    field,
    foreign_key,
    migrator,
    ordered_by,
    use_database,
)
from hinoki.orm.introspect import (
    RawColumn,
    RawSchema,
    RawTable,
    build_live,
    read_schema,
)
from hinoki.orm.migrations import (
    create_table_sql,
    diff,
    plan,
    state_of,
    table_state,
)
from hinoki.orm.modelsource import render_models
from hinoki.orm.queryset import refuse_unsupported_columns
from hinoki.pagination import PageParams
from hinoki.resources import crud
from hinoki.runtime.kiso import KisoWorker
from hinoki.schema import JsonValue, derive
from hinoki.testing import ASGIClient
from tests.kisoservertest import JSON, fetch

VALUES: list[JsonValue] = [
    {"a": [1, None, {"b": False}]},
    [1, "two", 3.5],
    [],
    {},
    "text",
    "",
    "5",
    '{"looks": "like json"}',
    "null",
    0,
    -7,
    2**63,
    10**30,
    1.0,
    -0.25,
    True,
    False,
    None,
]


class Holder(Model, table="json_value_holders"):
    id: int = field(primary_key=True)
    payload: JsonValue
    extra: JsonValue | None = None
    options: dict[str, Any] | None = None


class Dated(Model, table="json_value_dated"):
    """A date column makes rows take the column-reader path."""

    id: int = field(primary_key=True)
    day: date
    payload: JsonValue


class Child(Model, table="json_value_children"):
    id: int = field(primary_key=True)
    holder_id: int = foreign_key(Holder, on_delete=OnDelete.CASCADE)


@derive(Holder)
class HolderOut(Schema):
    pass


@derive(Holder, exclude=("id",), partial=True)
class HolderPatch(Schema):
    pass


class Listing(Model, table="json_value_listings"):
    id: int = field(primary_key=True)
    items: list[JsonValue]
    keyed: dict[str, JsonValue] | None = None


@derive(Dated)
class DatedOut(Schema):
    pass


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 3


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Leveled(Model, table="json_value_levels"):
    id: int = field(primary_key=True)
    levels: list[Level] = field(default_factory=list)
    keyed: dict[str, Any] = field(default_factory=dict)


class Body(Schema):
    payload: JsonValue
    items: list[JsonValue] = Field(default_factory=list)


TABLES: tuple[type[Model], ...] = (Holder, Dated, Child, Listing, Leveled)

BACKENDS = {
    "sqlite": None,
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL"),
}


@pytest.fixture(
    params=[
        pytest.param(
            name,
            marks=pytest.mark.skipif(
                name != "sqlite" and url is None, reason=f"no {name} database URL"
            ),
        )
        for name, url in BACKENDS.items()
    ]
)
async def url(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[str]:
    backend: str = request.param
    found = BACKENDS[backend] or f"sqlite://{tmp_path / 'values.sqlite3'}"
    database = await Database.connect(found, max_size=1)
    await drop(database)
    for model in TABLES:
        await database.aexecute(
            create_table_sql(model.__table__, table_state(model), backend)
        )
    database.close()
    yield found
    database = await Database.connect(found, max_size=1)
    await drop(database)
    database.close()


async def drop(database: Database) -> None:
    for model in reversed(TABLES):
        await database.aexecute(f"DROP TABLE IF EXISTS {model.__table__}")


@pytest.fixture
async def db(url: str) -> AsyncIterator[Database]:
    database = await Database.connect(url, max_size=2)
    with use_database(database):
        yield database
    database.close()


def identical(first: object, second: object) -> bool:
    return json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def exact(first: object, second: object) -> bool:
    """``identical``, with the same exact type at every level: a ``str`` subclass
    serialises and compares like ``str`` but must not reach a caller."""
    if type(first) is not type(second):
        return False
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(
            exact(item, second[key]) for key, item in first.items()
        )
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(map(exact, first, second))
    return first == second


async def insert_outside(db: Database, key: int, text: str) -> None:
    """A row another program writes: JSON text in a literal, as the type of a
    JSON column differs per backend."""
    quoted = text.replace("'", "''")
    await db.aexecute(
        f"INSERT INTO json_value_holders (id, payload) VALUES ({key}, '{quoted}')"  # noqa: S608 - synthetic literals
    )
    await db.aexecute(
        "INSERT INTO json_value_dated (id, day, payload) "  # noqa: S608 - synthetic literals
        f"VALUES ({key}, '2026-01-02', '{quoted}')"
    )


async def test_rows_written_elsewhere_read_as_stored(db: Database) -> None:
    for key, value in enumerate(VALUES):
        await insert_outside(db, key, json.dumps(value))
        await Child.acreate(id=key, holder_id=key)
    for key, value in enumerate(VALUES):
        child: Any = await Child.filter(id=key).select_related("holder").aget()
        projected: Any = (await Holder.filter(id=key).aproject(HolderOut))[0]
        converted: Any = await Holder.aget_as(HolderOut, id=key)
        found = [
            (await Holder.aget(id=key)).payload,
            (await Dated.aget(id=key)).payload,
            child.holder.payload,
            projected.payload,
            converted.payload,
            *await python_path_reads(key),
        ]
        assert all(exact(item, value) for item in found), (value, found)


async def python_path_reads(key: int) -> list[object]:
    """The payload of one ``Dated`` row, which has a column reader, through the
    projection and pagination paths."""
    query = Dated.filter(id=key)
    projected: Any = (await query.aproject(DatedOut))[0]
    page: Any = await query.apaginate(PageParams(page=1, page_size=5))
    shaped: Any = await query.apaginate_as(DatedOut, PageParams(page=1, page_size=5))
    return [projected.payload, page.items[0].payload, shaped.items[0].payload]


def test_a_text_annotation_declares_a_json_value_column() -> None:
    class Deferred(Model, table="json_value_deferred"):
        id: int = field(primary_key=True)
        payload: "JsonValue"
        extra: "JsonValue | None" = None

    kinds = {name: item.kind for name, item in Deferred.__field_types__.items()}
    assert kinds == {"id": "int", "payload": "jsonvalue", "extra": "jsonvalue"}
    assert Deferred.__json_null_columns__ == {"payload"}
    assert Deferred.validate_values({"payload": None, "extra": None})


async def test_writes_round_trip_every_kind(db: Database) -> None:
    for key, value in enumerate(VALUES):
        made = await Holder.acreate(id=key, payload=value)
        dated = await Dated.acreate(id=key, day=date(2026, 1, 2), payload=value)
        loaded = await Holder.aget(id=key)
        assert identical(made.payload, value), value
        assert identical(dated.payload, value), value
        assert identical(loaded.payload, value), value
        assert identical((await Dated.aget(id=key)).payload, value), value
        updated = await Holder.aupdate(id=key, payload=[value])
        assert identical(updated.payload, [value]), value


async def test_db_fetch_returns_a_plain_string(db: Database) -> None:
    await Holder.acreate(id=1, payload="text")
    read = "SELECT payload FROM json_value_holders"
    outside = await db.afetch(read)
    async with db.atomic():
        inside = await db.afetch(read)
    assert [type(rows[0]["payload"]) for rows in (outside, inside)] == [str, str]
    assert outside[0]["payload"] == "text"
    # A raw row is JSON text to ``from_row``: refused, or silently decoded.
    with pytest.raises(FieldError, match="not valid JSON"):
        Holder.from_row({"id": 1, "payload": outside[0]["payload"]})
    await Holder.acreate(id=2, payload="5")
    raw = (await db.afetch(f"{read} WHERE id = 2"))[0]["payload"]
    assert (raw, Holder.from_row({"id": 2, "payload": raw}).payload) == ("5", 5)
    assert (await Holder.aget(id=2)).payload == "5"


class Adopted(Model, table="json_value_adopted"):
    """``str`` and ``StrEnum`` columns over database JSON columns; the date keeps
    the rows on the ``from_row`` path."""

    id: int = field(primary_key=True)
    name: str
    color: Color
    day: date


async def test_text_columns_over_json_columns_read_their_own_type(url: str) -> None:
    database = await Database.connect(url, max_size=1)
    kind = "jsontext" if database.dialect == "sqlite" else "jsonb"
    try:
        await database.aexecute("DROP TABLE IF EXISTS json_value_adopted")
        await database.aexecute(
            "CREATE TABLE json_value_adopted "
            f"(id bigint PRIMARY KEY, name {kind}, color {kind}, day text)"
        )
        await database.aexecute(
            "INSERT INTO json_value_adopted "
            "VALUES (1, '\"ada\"', '\"blue\"', '2026-01-02')"
        )
        with use_database(database):
            loaded = [await Adopted.aget(id=1), *await Adopted.filter(id=1)]
        for row in loaded:
            assert (type(row.name), row.name) == (str, "ada")
            assert row.color is Color.BLUE
            assert row.changes == {}
    finally:
        await database.aexecute("DROP TABLE IF EXISTS json_value_adopted")
        database.close()


def test_json_comparison_reads_a_subclass_as_its_base_type() -> None:
    class Ratio(float):
        pass

    same: list[tuple[Any, Any]] = [
        (3, Level.HIGH),
        ([3], [Level.HIGH]),
        ({"level": 1}, {"level": Level.LOW}),
        ("red", Color.RED),
        (0.5, Ratio(0.5)),
    ]
    different: list[tuple[Any, Any]] = [
        (1, True),
        (1, 1.0),
        (1.0, Level.LOW),
        (True, Level.LOW),
        (1, Ratio(1)),
        (3, Level.LOW),
    ]
    assert [core.same_json(a, b) for a, b in same] == [True] * len(same)
    assert [core.same_json(a, b) for a, b in different] == [False] * len(different)


async def test_assigning_the_same_enum_members_changes_nothing(db: Database) -> None:
    await Leveled.acreate(id=1, levels=[Level.HIGH], keyed={"at": Level.LOW})
    loaded = await Leveled.aget(id=1)
    loaded.levels = [Level.HIGH]
    loaded.keyed = {"at": Level.LOW}
    assert loaded.changes == {}
    loaded.levels = [Level.LOW]
    loaded.keyed = {"at": True}
    assert set(loaded.changes) == {"levels", "keyed"}


@pytest.mark.parametrize("order", ["payload", "-payload"])
def test_a_json_value_column_cannot_be_the_default_order(order: str) -> None:
    class Unordered(Model, table="json_value_unordered"):
        id: int = field(primary_key=True)
        payload: JsonValue

    with pytest.raises(RegistrationError, match="payload is a JsonValue column"):
        ordered_by("id", order)(Unordered)
    assert Unordered.__ordering__ == ()


def test_introspection_remarks_on_postgres_json_columns() -> None:
    table = RawTable(
        "documents",
        columns=[
            RawColumn("id", "bigint", False),
            RawColumn("old", "json", True),
            RawColumn("new", "jsonb", True),
        ],
        primary_key=("id",),
    )
    live = build_live(RawSchema("postgres", {"documents": table}))
    (note,) = live.notes["documents"]
    assert note.startswith("old is a PostgreSQL json column")
    assert f"# TODO: {note}" in render_models(live)
    assert not build_live(RawSchema("sqlite", {"documents": table})).notes


async def test_a_postgres_json_column_cannot_compare_values(url: str) -> None:
    database = await Database.connect(url, max_size=1)
    if database.dialect != "postgres":
        database.close()
        pytest.skip("the json type is PostgreSQL's")
    try:
        await database.aexecute("DROP TABLE json_value_holders CASCADE")
        await database.aexecute(
            "CREATE TABLE json_value_holders (id bigint PRIMARY KEY, "
            "payload json NOT NULL, extra json, options json)"
        )
        with use_database(database):
            await Holder.acreate(id=1, payload={"a": 1})
            assert (await Holder.aget(id=1)).payload == {"a": 1}
            assert await Holder.filter(extra=None).acount() == 1
            assert await Holder.filter(payload__isnull=False).acount() == 1
            for condition in (
                {"payload": {"a": 1}},
                {"payload__ne": 1},
                {"payload__in": [1]},
                {"payload__not_in": [1]},
                {"payload": None},
                {"options": {"a": 1}},
            ):
                with pytest.raises(DatabaseError):
                    await Holder.filter(**condition).acount()
            with pytest.raises(DatabaseError):
                await Holder.all().order_by("options")
        live = build_live(await read_schema(database))
        assert len(live.notes["json_value_holders"]) == 3
    finally:
        database.close()


async def test_a_stored_string_loads_inside_a_transaction(db: Database) -> None:
    async with db.atomic():
        await Holder.acreate(id=1, payload="text")
        assert (await Dated.acreate(id=1, day=date(2026, 1, 2), payload="x")).payload
        assert (await Holder.aget(id=1)).payload == "text"
        assert (await Dated.aget(id=1)).payload == "x"


async def test_text_written_elsewhere_compares_as_the_database_does(
    db: Database,
) -> None:
    await insert_outside(db, 1, json.dumps({"a": 1}))
    await insert_outside(db, 2, "1.0")
    compact = await Holder.filter(payload={"a": 1}).acount()
    number = await Holder.filter(payload=1).acount()
    # SQLite compares the stored text, PostgreSQL the jsonb value.
    expected = (0, 0) if db.dialect == "sqlite" else (1, 1)
    assert (compact, number) == expected
    assert (await Holder.aget(id=1)).payload == {"a": 1}
    await Holder.acreate(id=3, payload={"b": 1, "a": 2})
    reordered = await Holder.filter(payload={"a": 2, "b": 1}).acount()
    assert reordered == (0 if db.dialect == "sqlite" else 1)


async def test_not_in_and_exclude_compare_whole_values(db: Database) -> None:
    await Holder.acreate(id=1, payload={"a": 1}, extra=1)
    await Holder.acreate(id=2, payload=None, extra=None)
    await Holder.acreate(id=3, payload=[1], extra=2)
    if db.dialect not in {"sqlite", "postgres"}:
        with pytest.raises(FieldError, match="only __isnull"):
            await Holder.exclude(payload=1)
        return

    async def keys(query: Any) -> list[int]:
        return [row.id for row in await query.order_by("id")]

    assert await keys(Holder.filter(payload__not_in=[{"a": 1}])) == [2, 3]
    assert await keys(Holder.filter(payload__not_in=[None])) == [1, 3]
    assert await keys(Holder.filter(extra__not_in=[1])) == [3]
    assert await keys(Holder.exclude(extra=1)) == [2, 3]
    assert await keys(Holder.exclude(extra__in=[1, 2])) == [2]
    with pytest.raises(FieldError, match="cannot hold None"):
        Holder.filter(extra__not_in=[None])
    with pytest.raises(FieldError, match="cannot compare with None"):
        Holder.filter(payload__not_in=None)


async def test_dict_columns_keep_holding_any_value(db: Database) -> None:
    for key, value in enumerate(("hello", '{"x": 1}', 42, True, [1, "a"])):
        made = await Holder.acreate(id=key, payload=0, options=value)
        assert identical(made.options, value), value
        assert identical((await Holder.aget(id=key)).options, value), value


async def test_containers_of_json_values_stay_json_columns(db: Database) -> None:
    items: list[JsonValue] = [1, "a", [None], {"b": True}]
    made = await Listing.acreate(id=1, items=items, keyed={"k": items})
    loaded = await Listing.aget(id=1)
    assert identical(made.items, items)
    assert identical(loaded.items, items)
    assert identical(loaded.keyed, {"k": items})


async def test_a_large_float_keeps_its_value(db: Database) -> None:
    await Holder.acreate(id=1, payload=1e300)
    # PostgreSQL prints it as an integer, so only the value is the same.
    assert (await Holder.aget(id=1)).payload == pytest.approx(1e300)


async def test_none_is_json_null_unless_the_column_is_optional(db: Database) -> None:
    await Holder.acreate(id=1, payload=None, extra=None)
    rows = await db.afetch(
        "SELECT payload IS NULL AS payload, extra IS NULL AS extra "
        "FROM json_value_holders"
    )
    assert [bool(rows[0]["payload"]), bool(rows[0]["extra"])] == [False, True]
    assert await Holder.filter(payload=None).acount() == 1
    assert await Holder.filter(payload__ne=None).acount() == 0
    assert await Holder.filter(extra=None).acount() == 1
    assert await Holder.filter(extra__isnull=True).acount() == 1
    await db.aexecute("UPDATE json_value_holders SET extra = 'null'")
    assert (await Holder.aget(id=1)).extra is None
    assert await Holder.filter(extra=None).acount() == 0
    # Inside ``__in`` of an optional column ``None`` is SQL NULL: it matches nothing.
    await Holder.acreate(id=2, payload=0, extra="x")
    assert await Holder.filter(extra__in=[None, "x"]).acount() == 1
    with pytest.raises(FieldError, match="cannot compare with None"):
        Holder.filter(extra__in=None)


async def test_bulk_writes_and_get_by_none(db: Database) -> None:
    rows = await Holder.abulk_create(
        [{"id": 1, "payload": "text"}, {"id": 2, "payload": None, "extra": [0]}]
    )
    rows[0].payload = None
    rows[1].payload = "5"
    await Holder.abulk_update(rows)
    assert (await Holder.aget(payload=None)).id == 1
    assert (await Holder.aget(payload="5")).id == 2
    assert (await Holder.aget(extra=[0])).id == 2
    assert (await Holder.aget(extra=None)).id == 1
    changed = await Holder.filter(payload=None).aupdate(
        {"extra": "seen"}, returning=False
    )
    assert changed == 1
    assert (await Holder.aget(id=1)).extra == "seen"


async def test_filters_compare_whole_json_values(db: Database) -> None:
    for key, value in enumerate(("text", 5, [1], {"a": 1})):
        await Holder.acreate(id=key, payload=value)
        assert await Holder.filter(payload=value).acount() == 1, value
        assert (await Holder.aget(payload=value)).id == key
    assert await Holder.filter(payload__in=["text", [1]]).acount() == 2
    assert await Holder.filter(payload__ne="text").acount() == 3


@pytest.mark.parametrize("lookup", ["payload__contains", "payload__gt"])
def test_other_comparisons_are_refused(lookup: str) -> None:
    with pytest.raises(FieldError, match="does not apply to a JsonValue column"):
        Holder.filter(**{lookup: "a"})


async def test_ordering_and_unusable_operands_are_refused(db: Database) -> None:
    with pytest.raises(FieldError, match="cannot be ordered by"):
        await Holder.all().order_by("payload")
    with pytest.raises(FieldError, match="not a JSON value"):
        await Holder.filter(payload=date(2026, 1, 1))


@pytest.mark.parametrize("dialect", ["mysql", "mariadb"])
def test_mysql_refuses_to_compare_a_json_value(dialect: str) -> None:
    filters: list[tuple[str, str, list[Any]]] = [("payload", "eq", ["x"])]
    with pytest.raises(FieldError, match="only __isnull is supported"):
        refuse_unsupported_columns(Holder, filters, (), dialect)
    refuse_unsupported_columns(Holder, [("payload", "isnull", [])], (), dialect)


def nested(containers: int) -> JsonValue:
    value: JsonValue = 1
    for _ in range(containers):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (float("nan"), "type"),
        ([float("inf")], "type"),
        ({1: 2}, "type"),
        ({1, 2}, "type"),
        ((1,), "type"),
        (date(2026, 1, 1), "type"),
        ("a\x00", "nul"),
        ({"a\x00": 1}, "key_nul"),
        ("\ud800", "type"),
        (nested(128), "depth"),
    ],
)
def test_a_value_json_cannot_hold_is_refused(value: Any, code: str) -> None:
    with pytest.raises(ModelValidationError) as raised:
        Holder.validate_values({"payload": value})
    assert [item.code for item in raised.value.details] == [code]
    with pytest.raises(ValidationError):
        Body(payload=value)


def test_an_encoded_parameter_is_written_as_given() -> None:
    encoded = core.JsonParam([1])
    assert Holder.validate_values({"payload": encoded}) == {"payload": encoded}


def test_a_refusal_names_the_place_inside_the_value() -> None:
    with pytest.raises(ModelValidationError) as raised:
        Holder.validate_values({"payload": {"a": [0, {1}]}})
    assert raised.value.details[0].path == "payload.a[1]"


def test_a_self_referring_value_is_refused() -> None:
    loop: list[Any] = []
    loop.append(loop)
    with pytest.raises(ModelValidationError):
        Holder.validate_values({"payload": loop})


async def test_the_deepest_value_round_trips(db: Database) -> None:
    await Holder.acreate(id=1, payload=nested(127))
    assert identical((await Holder.aget(id=1)).payload, nested(127))


async def test_a_stored_value_nested_too_deeply_is_named(db: Database) -> None:
    await insert_outside(db, 1, "[" * 150 + "]" * 150)
    with pytest.raises(DatabaseError, match="nested more than 127 containers"):
        await Holder.aget(id=1)


async def test_a_change_of_json_type_is_saved(db: Database) -> None:
    await Holder.acreate(id=1, payload={"a": 1}, options={"b": [0]})
    row = await Holder.aget(id=1)
    assert not row.changed_fields
    row.payload = {"a": True}
    row.options = {"b": [False]}
    assert row.changed_fields == ("payload", "options")
    assert row.was_changed("payload")
    await row.asave()
    loaded = await Holder.aget(id=1)
    assert identical(loaded.payload, {"a": True})
    assert identical(loaded.options, {"b": [False]})


def test_a_json_value_column_takes_no_constraints_or_key() -> None:
    with pytest.raises(RegistrationError, match="constraints do not apply"):

        class Limited(Model, table="json_value_limited"):
            id: int = field(primary_key=True)
            payload: JsonValue = field(max_length=3)

    with pytest.raises(RegistrationError, match="cannot be the primary key"):

        class Keyed(Model, table="json_value_keyed"):
            payload: JsonValue = field(primary_key=True)


def test_validators_run_on_a_json_value_column() -> None:
    def no_zero(value: Any) -> None:
        if value == 0:
            raise ValueError("zero")

    class Checked(Model, table="json_value_checked"):
        id: int = field(primary_key=True)
        payload: JsonValue = field(validators=(no_zero,))

    assert Checked.validate_values({"payload": [0]}) == {"payload": [0]}
    with pytest.raises(ModelValidationError):
        Checked.validate_values({"payload": 0})


def test_sqlite_keeps_new_json_columns_as_text() -> None:
    sql = create_table_sql(Holder.__table__, table_state(Holder), "sqlite")
    assert '"payload" jsontext NOT NULL' in sql


def test_changing_a_dict_column_to_json_value_plans_nothing() -> None:
    def declared(kind: Any) -> type[Model]:
        class Moved(Model, table="json_value_moved"):
            id: int = field(primary_key=True)
            payload: kind

        return Moved

    for dialect in ("sqlite", "postgres"):
        before = state_of([declared(dict[str, Any])], dialect)
        after = state_of([declared(JsonValue)], dialect)
        assert diff(before, after, dialect) == []


async def test_a_new_column_is_filled_by_the_database_not_by_python(
    url: str, tmp_path: Path
) -> None:
    def declared(columns: dict[str, tuple[Any, Any]]) -> type[Model]:
        annotations = {"id": int} | {name: kind for name, (kind, _) in columns.items()}
        defaults = {name: default for name, (_, default) in columns.items()}
        body = {"__annotations__": annotations, "id": field(primary_key=True)}
        return cast(
            "type[Model]",
            type("Grown", (Model,), body | defaults, table="json_value_grown"),
        )

    dialect = url.split(":", maxsplit=1)[0]
    database = await Database.connect(url, max_size=1)
    try:
        for table in ("json_value_grown", "hinoki_migrations"):
            await database.aexecute(f"DROP TABLE IF EXISTS {table}")
        plan([declared({})], tmp_path, "initial", dialect=dialect)
        await migrator.apply(database, tmp_path)
        await database.aexecute("INSERT INTO json_value_grown (id) VALUES (1)")
        required = declared({"value": (JsonValue, "x")})
        with pytest.raises(DestructiveMigration):
            plan([required], tmp_path, "required", dialect=dialect)
        grown: Any = declared({"value": (JsonValue | None, "x")})
        plan([grown], tmp_path, "optional", dialect=dialect)
        await migrator.apply(database, tmp_path)
        with use_database(database):
            assert (await grown.aget(id=1)).value is None
    finally:
        for table in ("json_value_grown", "hinoki_migrations"):
            await database.aexecute(f"DROP TABLE IF EXISTS {table}")
        database.close()


def test_a_filter_set_cannot_declare_a_json_column() -> None:
    class ByPayload(FilterSet):
        payload: Eq[str]

    with pytest.raises(RegistrationError, match="payload"):
        ByPayload.check(Holder)


@pytest.mark.parametrize("declared", ["jsontext", "jsonb"])
async def test_introspection_reads_new_and_older_sqlite_columns(
    tmp_path: Path, declared: str
) -> None:
    path = tmp_path / "live.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            f"CREATE TABLE things (id integer PRIMARY KEY, payload {declared} NOT NULL)"
        )
    connection.close()
    database = await Database.connect(f"sqlite://{path}")
    try:
        live = build_live(await read_schema(database))
    finally:
        database.close()
    assert live.state["tables"]["things"]["columns"]["payload"]["type"] == "jsonb"
    source = render_models(live)
    assert "payload: JsonValue" in source
    assert "from hinoki.schema import JsonValue" in source


@http.get("/value/{key}")
def stored(key: int) -> JsonValue:
    return VALUES[key]


@http.get("/values")
def listed() -> list[JsonValue]:
    return VALUES


@http.get("/unusable")
def unusable() -> JsonValue:
    return {1, 2}  # type: ignore[return-value]


@http.post("/body", status=200)
def echo(data: Body) -> Body:
    return data


async def test_bodies_and_return_values_hold_any_json() -> None:
    app = Hinoki(include=[stored, listed, unusable, echo], openapi_url="/openapi.json")
    async with ASGIClient(app) as client:
        assert identical((await client.get("/values")).body, VALUES)
        assert (await client.get("/value/4")).body == "text"
        assert (await client.get("/unusable")).status == 500
        for value in VALUES:
            sent = {"payload": value, "items": [value]}
            answer = await client.post("/body", json=sent)
            assert identical(answer.body, sent), value
        missing = await client.post("/body", json={})
        assert missing.body["details"][0]["code"] == "required"
        document = (await client.get("/openapi.json")).body
    body = document["components"]["schemas"]["Body"]
    assert body["properties"]["payload"] == {}
    assert body["required"] == ["payload"]


async def test_the_native_server_validates_and_encodes_json_values() -> None:
    worker = KisoWorker(Hinoki(include=[stored, echo]), "127.0.0.1", 0)
    port = await worker.start()
    try:
        text = await fetch(port, "GET", "/value/4")
        good = b'{"payload":[123456789012345678901234567890],"items":["a",null]}'
        bad = b'{"payload":"\\u0000"}'
        echoed, refused = [
            await fetch(
                port,
                "POST",
                "/body",
                JSON + f"content-length: {len(body)}\r\n",
                body=body,
            )
            for body in (good, bad)
        ]
    finally:
        await worker.stop()
    assert (text.status, text.body) == (200, b'"text"')
    assert (echoed.status, echoed.body) == (200, good)
    assert refused.status == 422
    assert b'"code":"nul"' in refused.body


async def test_generated_crud_accepts_and_returns_any_value(url: str) -> None:
    resource = crud(
        Holder,
        path="/holders",
        read=HolderOut,
        create=HolderOut,
        update=HolderPatch,
        public_writes=True,
    )
    app = Hinoki(include=[resource], modules=[DatabaseModule(url)])
    async with ASGIClient(app) as client:
        for key, value in enumerate(("text", [1], None, 7)):
            sent = {"id": key, "payload": value}
            created = await client.post("/holders", json=sent)
            assert created.status == 201, created.body
            assert identical(created.body["payload"], value)
            shown = await client.get(f"/holders/{key}")
            assert identical(shown.body["payload"], value)
        unchanged = await client.patch("/holders/0", json={})
        cleared = await client.patch("/holders/0", json={"payload": None})
        restored = await client.patch("/holders/0", json={"payload": "text"})
        listed_rows = await client.get("/holders")
    assert (unchanged.body["payload"], cleared.body["payload"]) == ("text", None)
    assert restored.body["payload"] == "text"
    assert [row["payload"] for row in listed_rows.body["items"]] == [
        "text",
        [1],
        None,
        7,
    ]


class Remembered(HashRecord):
    namespace = "json-value"
    ttl = 60

    payload: JsonValue
    note: str = "x"


async def test_a_hash_record_keeps_the_json_kind() -> None:
    with use_cache(MemoryCache()):
        samples: tuple[JsonValue, ...] = ("text", "5", 5, None, [None], {"a": "b"})
        for value in samples:
            key = await Remembered(payload=value).acreate()
            loaded = await Remembered.aget(key)
            assert loaded is not None
            assert identical(loaded.payload, value), value
        assert await Remembered.aupdate(key, payload="after")
        updated = await Remembered.aget(key)
    assert updated is not None
    assert updated.payload == "after"


@pytest.mark.parametrize(
    ("value", "shown"), [("1", "&quot;1&quot;"), (1, "1"), (None, "null")]
)
def test_the_admin_shows_a_json_value_as_json(value: Any, shown: str) -> None:
    found = {item.name: item for item in fields_for(Holder, creating=False)}
    control = plain_control(found["payload"], value, "", zone=UTC)
    assert f'value="{shown}"' in str(control)


def test_an_email_template_treats_a_json_value_as_untyped() -> None:
    with pytest.raises(mail.TemplateError) as raised:
        mail.Template(name="j", subject="s", html="{{ payload }}", context=Body)
    assert raised.value.reason is mail.TemplateReason.UNSUPPORTED_FIELD
