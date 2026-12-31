"""``field(encrypted=True)``: plaintext in the model, sealed text in the database."""

import base64
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from hinoki import Access, Hinoki, Public, crud
from hinoki.admin import Admin, ModelAdmin, Tab
from hinoki.crypto import KeyRing, KeyRingError
from hinoki.db import Database, DatabaseModule, ordered_by, table, unique
from hinoki.errors import FieldError, ModelValidationError, RegistrationError
from hinoki.fields import UNSET, Secret, Unset
from hinoki.filters import Eq, FilterSet, Search
from hinoki.orm import (
    Count,
    Max,
    Model,
    OnDelete,
    field,
    foreign_key,
    use_database,
)
from hinoki.orm.drift import column_differences
from hinoki.orm.migrations import column_state
from hinoki.orm.queryset import refuse_unsupported_columns
from hinoki.resources import RowScope
from hinoki.schema import Schema
from hinoki.settings import DatabaseSettings
from hinoki.testing import ASGIClient
from tests.adminpagestest import SECRET, Open

TABLE = "enc_patient"


def key(kid: str, byte: int) -> Secret:
    material = base64.urlsafe_b64encode(bytes([byte]) * 32).decode().rstrip("=")
    return Secret(f"{kid}:{material}")


class Patient(Model, table=TABLE):
    id: int = field(primary_key=True)
    name: str
    ssn: str = field(encrypted=True, max_length=20)
    note: str | None = field(encrypted=True, default=None)


class PatientOut(Schema):
    id: int
    ssn: str
    note: str | None


URLS = {
    "sqlite": "",
    "postgres": os.environ.get("HINOKI_TEST_DATABASE_URL", ""),
    "mysql": os.environ.get("HINOKI_TEST_MYSQL_URL", ""),
    "mariadb": os.environ.get("HINOKI_TEST_MARIADB_URL", ""),
}


@pytest.fixture(params=list(URLS))
async def db(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[Database]:
    dialect = request.param
    url = URLS[dialect] or (
        f"sqlite://{tmp_path}/enc.db" if dialect == "sqlite" else ""
    )
    if not url:
        pytest.skip("missing database URL")
    database = await Database.connect(url, keyring=KeyRing.parse(key("k1", 1)))
    text = "LONGTEXT" if dialect in ("mysql", "mariadb") else "TEXT"
    try:
        await database.aexecute(f"DROP TABLE IF EXISTS {TABLE}")
        await database.aexecute(
            f"CREATE TABLE {TABLE} (id BIGINT PRIMARY KEY, name TEXT NOT NULL, "
            f"ssn {text} NOT NULL, note {text})"
        )
        with use_database(database):
            yield database
        await database.aexecute(f"DROP TABLE {TABLE}")
    finally:
        database.close()


async def stored(database: Database, pk: int) -> tuple[str, str | None]:
    """The raw columns, read without the model."""
    rows = await database.afetch("SELECT id, ssn, note FROM enc_patient ORDER BY id")
    (row,) = [found for found in rows if found["id"] == pk]
    return row["ssn"], row["note"]


async def assert_sealed(database: Database, pk: int, *secrets: str) -> None:
    for column, value in zip(await stored(database, pk), secrets, strict=False):
        assert column is not None and column.startswith("v1.k1.")
        assert value not in column


@pytest.mark.parametrize("returning", [True, False])
async def test_create_seals_and_reads_back_plaintext(
    db: Database, returning: bool
) -> None:
    row = await Patient(id=1, name="a", ssn="RSSMRA80A01", note="hidden").insert(
        returning=returning
    )

    assert (row.ssn, row.note) == ("RSSMRA80A01", "hidden")
    assert not row.changed_fields
    await assert_sealed(db, 1, "RSSMRA80A01", "hidden")
    loaded = await Patient.aget(id=1)
    assert (loaded.ssn, loaded.note) == ("RSSMRA80A01", "hidden")


async def test_none_stays_null_and_empty_text_is_sealed(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="")

    ssn, note = await stored(db, 1)
    assert ssn.startswith("v1.k1.") and note is None
    loaded = await Patient.aget(id=1)
    assert (loaded.ssn, loaded.note) == ("", None)
    assert [p.id for p in await Patient.filter(note__isnull=True)] == [1]


async def test_every_write_path_seals(db: Database) -> None:
    await Patient.abulk_create([{"id": 1, "name": "a", "ssn": "bulk-secret"}])
    await assert_sealed(db, 1, "bulk-secret")

    row = await Patient.aget(id=1)
    row.ssn = "saved-secret"
    await row.asave()
    assert row.ssn == "saved-secret"
    await assert_sealed(db, 1, "saved-secret")

    row.ssn = "bulkupdate-secret"
    await Patient.abulk_update([row])
    await assert_sealed(db, 1, "bulkupdate-secret")

    changed = await Patient.filter(id=1).aupdate({"ssn": "query-secret"})
    assert changed[0].ssn == "query-secret"
    await assert_sealed(db, 1, "query-secret")

    updated = await Patient.aupdate(id=1, ssn="class-secret")
    assert updated.ssn == "class-secret"
    await assert_sealed(db, 1, "class-secret")


async def test_upserts_seal(db: Database) -> None:
    for secret in ("upsert-one", "upsert-two"):
        row = await Patient.aupsert(
            conflict_target="id", id=1, name="a", ssn=secret, note="n"
        )
        assert row is not None and row.ssn == secret
        await assert_sealed(db, 1, secret)

    await Patient.abulk_upsert(
        [{"id": 1, "name": "a", "ssn": "many-secret"}], conflict_target="id"
    )
    await assert_sealed(db, 1, "many-secret")


async def test_saving_an_unchanged_row_keeps_the_stored_text(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="x")
    before = await stored(db, 1)

    row = await Patient.aget(id=1)
    row.name = "b"
    await row.asave()

    assert await stored(db, 1) == before


async def test_schema_projection_reads_plaintext(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="projected")

    out = await Patient.filter(id=1).aproject(PatientOut)

    assert [(p.ssn, p.note) for p in out] == [("projected", None)]


async def test_a_long_multibyte_value_fits(db: Database) -> None:
    class Big(Model, table=TABLE):
        id: int = field(primary_key=True)
        name: str
        ssn: str = field(encrypted=True)

    text = "è" * 32768  # 65536 bytes

    await Big.acreate(id=1, name="a", ssn=text)

    assert (await Big.aget(id=1)).ssn == text
    with pytest.raises(ModelValidationError):
        await Big.acreate(id=2, name="a", ssn=text + "a")


async def test_max_length_applies_to_the_plaintext(db: Database) -> None:
    with pytest.raises(ModelValidationError):
        await Patient.acreate(id=1, name="a", ssn="x" * 21)


async def test_a_value_moved_to_another_column_does_not_open(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="x", note="y")
    await db.aexecute("UPDATE enc_patient SET note = ssn")

    with pytest.raises(KeyRingError):
        await Patient.aget(id=1)


async def test_rotation_reads_old_values(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="old-value")

    db.keyring = KeyRing.parse((key("k2", 2), key("k1", 1)))
    row = await Patient.aget(id=1)
    assert row.ssn == "old-value"
    row.note = "new"
    await row.asave()

    ssn, note = await stored(db, 1)
    assert ssn.startswith("v1.k1.") and note is not None
    assert note.startswith("v1.k2.")


async def test_without_a_key_ring_nothing_is_written_or_read(db: Database) -> None:
    await Patient.acreate(id=1, name="a", ssn="x")
    db.keyring = None

    with pytest.raises(RuntimeError, match="keyring"):
        await Patient.acreate(id=2, name="a", ssn="plain")
    with pytest.raises(RuntimeError, match="keyring"):
        await Patient.aget(id=1)
    assert len(await db.afetch("SELECT id FROM enc_patient")) == 1


@pytest.mark.parametrize(
    "condition",
    [
        {"ssn": "x"},
        {"ssn__ne": "x"},
        {"ssn__in": ["x"]},
        {"ssn__contains": "x"},
        {"note__gt": "x"},
        {"ssn": None},
    ],
)
def test_filters_on_an_encrypted_column_are_refused(
    condition: dict[str, object],
) -> None:
    with pytest.raises(FieldError, match="encrypted"):
        Patient.filter(**condition)


async def test_ordering_grouping_and_aggregates_are_refused(db: Database) -> None:
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.all().order_by("ssn")
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.all().group_by("ssn").aaggregate(n=Count("id"))
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.all().aaggregate(top=Max("ssn"))


def test_migrations_make_an_unbounded_text_column() -> None:
    meta = Patient.__dataclass_fields__["ssn"].metadata
    (declared,) = meta.values()

    state = column_state(Patient, "ssn", str, declared)

    assert state["type"] == "longtext"


@pytest.mark.parametrize(
    "options", [{"unique": True}, {"index": True}, {"primary_key": True}]
)
def test_an_encrypted_column_cannot_be_a_key_or_indexed(
    options: dict[str, Any],
) -> None:
    with pytest.raises(RegistrationError, match="encrypted"):
        field(encrypted=True, **options)


def test_only_text_columns_can_be_encrypted() -> None:
    with pytest.raises(RegistrationError, match="encrypted"):

        class Wrong(Model, table="enc_wrong"):
            id: int = field(primary_key=True)
            number: int = field(encrypted=True)


@pytest.mark.parametrize("decorator", [ordered_by("ssn"), unique("name", "ssn")])
def test_model_options_cannot_name_an_encrypted_column(decorator: object) -> None:
    with pytest.raises(RegistrationError, match="encrypted"):

        @decorator  # type: ignore[operator]
        class Wrong(Model, table="enc_wrong"):
            id: int = field(primary_key=True)
            name: str
            ssn: str = field(encrypted=True)


def test_a_context_needs_encrypted() -> None:
    with pytest.raises(RegistrationError, match="context"):
        field(context="x")


class Visit(Model, table="enc_visit"):
    id: int = field(primary_key=True)
    patient_id: int = foreign_key(
        Patient, on_delete=OnDelete.CASCADE, related_name="visits"
    )


@pytest.fixture
async def visits(db: Database) -> AsyncIterator[Database]:
    await db.aexecute("DROP TABLE IF EXISTS enc_visit")
    await db.aexecute(
        "CREATE TABLE enc_visit (id BIGINT PRIMARY KEY, patient_id BIGINT NOT NULL)"
    )
    await Patient.acreate(id=1, name="a", ssn="related-secret")
    await Visit.acreate(id=1, patient_id=1)
    yield db
    await db.aexecute("DROP TABLE enc_visit")


async def test_a_joined_row_reads_plaintext(visits: Database) -> None:
    visit = await Visit.filter(id=1).select_related("patient").aget()

    assert visit.patient.ssn == "related-secret"  # type: ignore[attr-defined]


async def test_a_prefetched_row_reads_plaintext(visits: Database) -> None:
    (patient,) = await Patient.all().prefetch_related("visits")
    (visit,) = await Visit.all().prefetch_related("patient")

    related = visit.patient  # type: ignore[attr-defined]
    assert patient.ssn == related.ssn == "related-secret"


async def test_a_join_cannot_filter_or_order_by_an_encrypted_column(
    visits: Database,
) -> None:
    with pytest.raises(FieldError, match="encrypted"):
        await Visit.filter(patient__ssn="x")
    with pytest.raises(FieldError, match="encrypted"):
        await Visit.all().order_by("patient__ssn")
    with pytest.raises(FieldError, match="encrypted"):
        await Visit.all().group_by("patient__ssn").aaggregate(n=Count("id"))
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.all().order_by("ssn").apaginate()


def test_a_filterset_cannot_name_an_encrypted_column() -> None:
    class BySsn(FilterSet):
        ssn: Eq[str]

    class Searching(FilterSet):
        search = Search("ssn")

    class Ordered(FilterSet):
        ordering = ("ssn",)

    for filters in (BySsn, Searching, Ordered):
        with pytest.raises(RegistrationError, match="encrypted"):
            filters.check(Patient)


class PatientAdmin(ModelAdmin[Patient]):
    columns = ("id", "name", "ssn")


def site() -> Admin:
    return Admin(access=Access(auth=Open(), permissions=[]), secret=SECRET)


def test_the_admin_search_box_skips_encrypted_columns() -> None:
    admin = site()
    admin.register(Patient, PatientAdmin, slug="patients")

    assert admin.models["patients"].search == ("name",)


@pytest.mark.parametrize(
    "options",
    [
        {"search": ("ssn",)},
        {"ordering": ("-ssn",)},
        {"sort_fields": {"name": "ssn"}},
        {"filters": ("ssn",)},
    ],
)
def test_the_admin_refuses_to_search_order_or_filter_by_them(
    options: dict[str, Any],
) -> None:
    entry = type("BadAdmin", (PatientAdmin,), options)

    with pytest.raises(RegistrationError, match="encrypted"):
        site().register(Patient, entry, slug="patients")


class PatientIn(Schema):
    id: int
    name: str
    ssn: str
    note: str | None = None


class PatientChange(Schema):
    ssn: str | Unset = UNSET
    note: str | Unset | None = UNSET


Patients = crud(
    Patient,
    path="/patients",
    read=PatientOut,
    create=PatientIn,
    update=PatientChange,
    access=Public("encrypted field tests"),
    public_writes=True,
)


async def test_generated_crud_writes_sealed_and_reads_plaintext(tmp_path: Path) -> None:
    url = f"sqlite://{tmp_path}/crud.db"
    ring = KeyRing.parse(key("k1", 1))
    database = await Database.connect(url, keyring=ring)
    app = Hinoki(include=[Patients], modules=[DatabaseModule(url, keyring=ring)])
    try:
        await database.aexecute(
            "CREATE TABLE enc_patient (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "ssn TEXT NOT NULL, note TEXT)"
        )
        async with ASGIClient(app) as client:
            made = await client.post(
                "/patients", json={"id": 1, "name": "a", "ssn": "s-1"}
            )
            assert made.status == 201, made.body
            await assert_sealed(database, 1, "s-1")
            patched = await client.patch(
                "/patients/1", json={"ssn": "s-2", "note": "n-2"}
            )
            assert patched.status == 200, patched.body
            await assert_sealed(database, 1, "s-2", "n-2")
            listed = await client.get("/patients")
            detail = await client.get("/patients/1")

        assert detail.body == {"id": 1, "ssn": "s-2", "note": "n-2"}
        assert detail.body in listed.body["items"]
    finally:
        database.close()


def test_the_database_settings_refuse_a_bad_key() -> None:
    with pytest.raises(ValueError, match="'<key id>:<key>'"):
        DatabaseSettings(encryption_keys=Secret("nonsense")).validate()
    module = DatabaseModule.from_settings(
        type("S", (), {"database": DatabaseSettings(encryption_keys=key("k1", 1))})
    )
    assert module.keyring is not None


async def test_the_table_decorator_names_the_context(db: Database) -> None:
    @table(TABLE)
    class Person(Model):
        id: int = field(primary_key=True)
        name: str
        ssn: str = field(encrypted=True)
        note: str | None = field(encrypted=True, default=None)

    await Person.acreate(id=1, name="a", ssn="moved")

    # The same table declared through Patient opens it.
    assert (await Patient.aget(id=1)).ssn == "moved"


def test_a_unique_option_cannot_name_an_encrypted_column() -> None:
    with pytest.raises(RegistrationError, match="encrypted"):

        class Wrong(Model, table="enc_wrong", unique=[("name", "ssn")]):
            id: int = field(primary_key=True)
            name: str
            ssn: str = field(encrypted=True)


def test_an_inherited_order_cannot_name_a_column_that_became_encrypted() -> None:
    @ordered_by("ssn")
    class Base(Model, abstract=True):
        ssn: str

    with pytest.raises(RegistrationError, match="encrypted"):

        class Wrong(Base, table="enc_wrong"):
            id: int = field(primary_key=True)
            ssn: str = field(encrypted=True)


class Doctor(Model, table="enc_doctor"):
    id: int = field(primary_key=True)
    patient_id: int = foreign_key(
        Patient, on_delete=OnDelete.CASCADE, related_name="doctors"
    )


@pytest.mark.parametrize(
    ("model", "column"), [(Patient, "ssn"), (Doctor, "patient__ssn")]
)
def test_a_row_scope_cannot_compare_an_encrypted_column(
    model: type[Model], column: str
) -> None:
    with pytest.raises(RegistrationError, match="encrypted"):
        RowScope.by_caller(model, column)


def test_crud_cannot_own_rows_by_an_encrypted_column() -> None:
    owned = crud(
        Patient,
        path="/owned",
        read=PatientOut,
        owner="ssn",
        access=Access(auth=Open(), permissions=[]),
    )

    with pytest.raises(RegistrationError, match="encrypted"):
        Hinoki(include=[owned])


def test_a_raw_filter_on_an_encrypted_column_is_refused_when_compiled() -> None:
    with pytest.raises(FieldError, match="encrypted"):
        refuse_unsupported_columns(Patient, [("ssn", "eq", ["x"])], (), "sqlite")
    refuse_unsupported_columns(Patient, [("note", "isnull", [])], (), "sqlite")


async def test_a_group_cannot_be_ordered_by_an_encrypted_column(db: Database) -> None:
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.all().group_by("name").order_by("ssn").aaggregate(n=Count("id"))


def test_the_admin_refuses_a_tab_that_compares_an_encrypted_column() -> None:
    entry = type("BadAdmin", (PatientAdmin,), {"tabs": (Tab("mine", {"ssn": "x"}),)})

    with pytest.raises(RegistrationError, match="encrypted"):
        site().register(Patient, entry, slug="patients")


def test_a_live_column_too_short_for_sealed_text_is_reported() -> None:
    declared = Patient.__dataclass_fields__["ssn"].metadata
    wanted = column_state(Patient, "ssn", str, next(iter(declared.values())))
    live = {**wanted, "type": "varchar(16)"}

    assert column_differences(wanted, live, dialect="postgres")


@pytest.mark.parametrize("lookup", ["ssn__contains", "ssn__ne", "ssn__in"])
def test_the_admin_refuses_a_tab_with_any_comparison(lookup: str) -> None:
    entry = type("BadAdmin", (PatientAdmin,), {"tabs": (Tab("mine", {lookup: "x"}),)})

    with pytest.raises(RegistrationError, match="encrypted"):
        site().register(Patient, entry, slug="patients")


def test_the_admin_keeps_a_tab_that_only_asks_for_null() -> None:
    tabs = (Tab("no note", {"note__isnull": True}),)
    entry = type("NullAdmin", (PatientAdmin,), {"tabs": tabs})

    site().register(Patient, entry, slug="patients")


async def test_an_upsert_cannot_target_an_encrypted_column(db: Database) -> None:
    row = {"id": 1, "name": "a", "ssn": "x"}

    with pytest.raises(FieldError, match="encrypted"):
        await Patient.aupsert(conflict_target="ssn", id=1, name="a", ssn="x")
    with pytest.raises(FieldError, match="encrypted"):
        await Patient.abulk_upsert([row], conflict_target=("id", "ssn"))


def test_repr_does_not_show_an_encrypted_value() -> None:
    shown = repr(Patient(id=1, name="visible", ssn="PLAIN", note="ALSO"))

    assert "visible" in shown
    assert "PLAIN" not in shown and "ALSO" not in shown
