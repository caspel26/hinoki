# Define models

A `Model` maps a Python class to one table. Annotated fields are the columns;
indexes, ordering and other options are [decorators](https://hinoki.caspel.dev/dev/model-options.md). A model
never opens a connection on import and never loads a relation implicitly.

```python
# notes/apps/billing/models.py
from datetime import datetime
from uuid import UUID, uuid4

from hinoki import db
from hinoki.orm import Model, OnDelete, field, foreign_key, pk
from hinoki.utils import utc_now


class Customer(Model):
    id: UUID = pk(default_factory=uuid4)
    name: str = field(max_length=120)
    email: str = field(max_length=254, unique=True)


@db.indexed("customer_id", "created_at")
@db.ordered_by("-created_at", "-id")
class Invoice(Model):
    id: UUID = pk(default_factory=uuid4)
    customer_id: UUID = foreign_key(
        Customer, on_delete=OnDelete.RESTRICT, related_name="invoices"
    )
    reference: str = field(max_length=40, unique=True)
    paid: bool = False
    created_at: datetime = field(default_factory=utc_now)
```

The tables are `billing_customers` and `billing_invoices`. Changing a model
never changes the database: create the tables with
`hinoki migrations plan billing` and `hinoki migrations apply`
([migrations](https://hinoki.caspel.dev/dev/migrations.md)).

## Declare columns

| Declaration | Column |
| --- | --- |
| `name: str` | required, not null |
| `note: str \| None = None` | nullable, optional in the constructor |
| `paid: bool = False` | default value |
| `id: UUID = pk(default_factory=uuid4)` | the primary key |
| `email: str = field(max_length=254, unique=True)` | bounded text, unique |
| `created_at: datetime = field(default_factory=utc_now, index=True)` | factory default, single-column index |
| `customer_id: UUID = foreign_key(Customer, on_delete=...)` | a reference ([relations](https://hinoki.caspel.dev/dev/relations.md)) |

`on_delete` is a database-level constraint rule emitted in migrations (`CASCADE`, `SET NULL`, `RESTRICT`, `NO ACTION`). By default Hinoki's ORM issues a single-table `DELETE` and leaves the rule to the database. When running against an existing database whose foreign keys are `NO ACTION DEFERRABLE INITIALLY DEFERRED` (such as a Django-created PostgreSQL schema), opt in to [Python-side `on_delete`](https://hinoki.caspel.dev/dev/relations.md#python-side-on_delete-for-adopted-schemas) with `enforce="python"`, delete or update child rows explicitly inside `db.atomic()`, or migrate the database constraints to `ON DELETE ...`; register `@app.error_handler(ForeignKeyViolation)` if you want `23503` mapped to `409`.

**Adopted tables and values the database does not fill in.** A table the
application did not create often has no database default for its key or
timestamps. Hinoki fills them in Python, so the model works unchanged:
`id: UUID = pk(default_factory=uuid4)` (or `uuid_pk()`, `uuid_pk(version=7)` and
the `UUIDModel` base), `created_at: datetime = field(default_factory=utc_now)`
(`TimestampedModel`), and `@db.timestamps()` refreshes `updated_at` on every ORM
update ([model options](https://hinoki.caspel.dev/dev/model-options.md#update-timestamps)). `hinoki db
introspect` renders the recognised database defaults (`now()`, `gen_random_uuid()`,
literal text, boolean and integer values) as these application defaults and keeps
every default as a `# db default:` comment; an unrecognised one stays a comment,
so add the factory where you want the application to supply the value
([adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)).

Every column is written on every insert: Hinoki never omits a column to let the
database fill it in, so a database default is never used and a column the
database generates (`GENERATED ALWAYS AS IDENTITY`, `GENERATED ALWAYS AS (...)
STORED`) refuses the value. A model field with no default over a column that has
one makes every create pass the value. Opt in to
[`HNK-DB-004`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults) to have `hinoki check
--live` list these columns.

`field()` takes `unique`, `index`, `max_length`, `primary_key`, `long_text`, `default`, `default_factory`,
`constraints` and `validators`, plus `repr`. The annotation gives the type and nullability.

`field(repr=False)` leaves a column out of `repr(model)`, so a value that is
not encrypted, such as a password hash or a token, does not reach a log through
`%r`: `password_hash: str = field(max_length=255, repr=False)`. Encrypted
columns are always left out. It changes nothing else: queries, `Schema`
responses and the admin still read the column.

`field(encrypted=True)` keeps a text column sealed in the database; see [encrypted model columns](https://hinoki.caspel.dev/dev/encryption.md#encrypt-a-model-column).
`field(hash_of="email")` adds a [keyed-hash lookup column](https://hinoki.caspel.dev/dev/encryption.md#look-up-an-exact-value) beside one.

* **One primary key.** `pk()` declares it; pass `default` or
  `default_factory` when the constructor may omit it. A nullable key
  (`int | None`) raises `RegistrationError` when the class is defined. Because
  Hinoki writes every column on insert and does not auto-increment integer keys
  in the database, use a Python-generated key for new models — especially with
  `crud()`: `id: UUID = uuid_pk()`, `id: UUID = uuid_pk(version=7)`, inherit
  from `UUIDModel`, or pass `pk(default_factory=...)`. A bare
  `id: int = pk()` (or `field(primary_key=True)`) without a default requires
  every `create`/`acreate` (and `crud()` via `create`/`assign`) to supply `id`
  explicitly.
* **Keyword-only constructor.** `Invoice(reference="INV-1", customer_id=c.id)`.
* **Indexes.** `field(index=True)` indexes one column; it cannot be combined
  with `unique=True` or `pk()`, which are already indexed. A `foreign_key` has
  no `index=` option: index it with `@db.indexed(...)`, or a composite index
  that starts with it, as `Invoice` does ([model options](https://hinoki.caspel.dev/dev/model-options.md)).
* **Composite uniqueness** is `@db.unique("a", "b")`; there is no nested
  `class Meta`.
* **Reserved names.** A column cannot take the name of a `Model` attribute
  (anything `dir(Model)` lists, such as `delete`, which an existing table may
  well have), a name that starts with `__`, or `returning`, the keyword option
  of `acreate` and `aupdate`. `metadata` and `objects` are not reserved. The
  source `hinoki db introspect` prints goes further and writes only plain ASCII
  names that are not Python keywords and not names the generated module itself
  reads (`str`, `bool`, `field`, `pk`, `datetime`, `UUID`, `utc_now`, a
  generated class name and so on); a column it cannot name is left out with
  a comment. A model written by hand can still use such a name. A class or mixin also cannot define a method the model uses
  internally, such as
  `remember`, `concrete` or `write_update`. Both raise `RegistrationError` when
  the class is defined; rename yours:

    <!-- doctest: continue -->
    ```python
    class Session(Model):
        id: int = pk()

        def keep_signed_in(self) -> None:  # `def remember` is refused
            ...
    ```

## Column types

| Python type | Stored as | Read back as |
| --- | --- | --- |
| `str`, `int`, `float`, `bool` | the backend's text, integer, float and boolean types | the same type |
| `UUID`, `datetime` | native on PostgreSQL; text on SQLite (`datetime` as UTC RFC 3339 with `Z`) | `UUID`, `datetime` (aware, UTC; a `datetime` field also reads SQLite text with no offset as UTC, over a `TIMESTAMP`, `DATETIME` or `TEXT` column, and refuses other text that is not RFC 3339; a `str` field over a `text` column keeps the text; see [SQLite storage](https://hinoki.caspel.dev/dev/databases.md#sqlite-storage)) |
| `dict[...]`, `list[...]` | JSON (JSON text on SQLite, text alias on MariaDB) | the stored JSON, decoded ([JSON columns](https://hinoki.caspel.dev/dev/models.md#json-columns)) |
| `hinoki.schema.JsonValue` | JSON, as above | any JSON value ([JSON columns](https://hinoki.caspel.dev/dev/models.md#json-columns)) |
| `bytes` | `BYTEA` on PostgreSQL, blob on SQLite | `bytes` |
| `date`, `time` | ISO text (`time` with microseconds, no timezone) | `date`, `time` |
| `timedelta` | whole microseconds, `bigint` | `timedelta` |
| `Enum` subclass | its value: `bigint` when every value is an integer, else text | the member |
| `IPv4Address`, `IPv6Address`, `IPv4Network`, `IPv6Network` | text | the `ipaddress` object; writes accept only that class |
| `Decimal` | exact, per backend (below) | `Decimal` |
| `str` with `field(long_text=True)` | `LONGTEXT` on MySQL and MariaDB, `text` on PostgreSQL and SQLite ([long text](https://hinoki.caspel.dev/dev/models.md#long-text-columns)) | `str` |

A stored value that does not read back as its annotation raises `FieldError`.
`date` and `timedelta` compare and order by value. A column type without a
SQL type (a set, tuple, `Literal`, `Path`, `Secret`, `Any`, `object`, or a
union of several types such as `int | str`) raises `RegistrationError` when the
class is defined. `Annotated[str, Field(max_length=32)]` sizes the column like
`field(max_length=32)`. SQLite's `contains` folds ASCII case only.

### JSON columns

`hinoki.schema.JsonValue` is any value a JSON document holds: an object, an array, a
string, a number, a boolean or `null`.

```python
import asyncio

from hinoki.db import Database
from hinoki.orm import Model, pk, use_database
from hinoki.orm.migrations import create_table_sql, table_state
from hinoki.schema import JsonValue


class Preference(Model, table="preferences"):
    id: int = pk()
    value: JsonValue
    note: JsonValue | None = None


async def main() -> None:
    database = await Database.connect("sqlite://preferences.sqlite3")
    sql = create_table_sql("preferences", table_state(Preference), "sqlite")
    await database.aexecute(sql)
    with use_database(database):
        await Preference.acreate(id=1, value="dark")
        await Preference.acreate(id=2, value=[1, {"a": True}])
        await Preference.acreate(id=3, value=None)
        assert (await Preference.aget(id=1)).value == "dark"
        assert (await Preference.aget(value=[1, {"a": True}])).id == 2
        assert (await Preference.aget(value=None)).id == 3  # JSON null
        assert await Preference.filter(note__isnull=True).acount() == 3
    database.close()


asyncio.run(main())
```

* **What is accepted.** Object keys are strings, numbers are finite, text has no
  NUL character and a value nests at most 127 containers. Anything else (a
  tuple, a set, a date, `NaN`) raises `ModelValidationError` before any SQL,
  with the path inside the value and the code `type`, `nul`, `key_nul` or
  `depth`. Validators run on the column; constraints and `pk()` are refused.
* **`None`.** A `JsonValue` column is `NOT NULL` and stores `None` as JSON
  `null`. A `JsonValue | None` column stores `None` as SQL `NULL`; a JSON `null`
  that another program stored there also reads as `None`, but `isnull` and
  `=None` do not match it.
* **Filters.** Equality, `__ne`, `__in`, `__not_in` and `__isnull` compare whole
  values. `contains` and ranges raise `FieldError`, and so does `order_by`;
  `@db.ordered_by` on the column raises `RegistrationError`. PostgreSQL compares
  `jsonb` columns, which migrations create, so key order and spacing do not
  matter and `1` equals `1.0`. SQLite
  compares the stored text: key order, spacing (Hinoki writes none) and the
  spelling of numbers (`1` or `1.0`) must match, so a row another program wrote
  with spaces reads normally but does not match. MySQL and MariaDB support only
  `__isnull`. A `FilterSet` cannot declare a JSON column.
* **PostgreSQL `json` columns.** The `json` type of an adopted table has no
  equality or ordering operator. Rows read and write, but comparing with a value
  (`=`, `__ne`, `__in`, `__not_in`) raises `DatabaseError` on `JsonValue`, `dict` and `list`
  columns, and so does ordering by a `dict` or `list` column. `__isnull` works,
  and so do `=None` and `__ne=None` where they test for SQL `NULL`; on a
  required `JsonValue` column they compare with JSON `null` and raise too.
  Change the column to `jsonb` to compare values.
* **Raw SQL.** `Model.from_row` reads a `str` in a JSON column as JSON text.
  `db.afetch` returns a stored string as that string, so `from_row` misreads one
  that is itself JSON text (`"5"` reads as `5`) and refuses the others; load rows
  through the query API.
* **Adding a column.** A Python default is not a database default. Adding a
  `NOT NULL` column is a destructive migration that fails on a table with rows,
  whatever the default; add it as `JsonValue | None`, and existing rows read
  `None`.
* **Numbers.** Fractions have double precision. PostgreSQL writes a very large
  float such as `1e300` back without an exponent, so it reads as an `int`. On
  SQLite a stored number too large for a double fails to read.
* **Deeper stored values.** A value nested more than 127 containers, written by
  another program, raises `DatabaseError` when it is read.
* **Changes.** `asave()` tells JSON types apart in every JSON column: replacing
  `1` with `True` or `1.0` is written.

A `dict[...]` or `list[...]` column does not check what it holds, neither the
top-level kind nor the items: a row returns the JSON that is stored, and a
response `Schema` that declares a `dict` refuses a stored list. Declare
`JsonValue` when a column holds more than one kind of value; changing the
annotation plans no migration.

SQLite tables created by Hinoki declare JSON columns as `jsontext`, which keeps
the text as written. A column declared `jsonb` on SQLite has numeric affinity:
SQLite converts a number stored alone in it, so a large integer loses digits and
`1.0` reads as `1`. Hinoki plans no change to such an existing column.

### Long text columns

A MySQL or MariaDB `text` column holds 64 KiB. `body: str = field(long_text=True)`
declares a column for longer values: `LONGTEXT` on MySQL and MariaDB, `text`
(which has no such limit) on PostgreSQL and SQLite. The migration state records
the logical type `longtext`, so the planner writes the right type for the backend
you plan for. A long text column must be a `str`, cannot have `max_length`, and
cannot be a primary key, unique or indexed (MySQL cannot index it whole);
`field(...)` raises `RegistrationError` for those options. Adding the option to an
existing `text` column plans a type change, which is destructive on MySQL and
MariaDB and a no-op elsewhere.

### `Decimal` columns

| Backend | Column | Filters and ordering |
| --- | --- | --- |
| PostgreSQL | `numeric` | `=`, `ne`, `in`, `isnull`, `gt`, `gte`, `lt`, `lte`, `order_by` |
| MySQL, MariaDB | `decimal(65,30)` | the same; read back with scale 30 (`Decimal("1.5")` returns as `Decimal("1.500…0")`, equal in value) |
| SQLite | `text` (its exact spelling) | `=`, `ne`, `in`, `isnull` only; `12.3` and `12.30` differ; range filters and `order_by` raise `FieldError` |

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
from decimal import Decimal


class Price(Model):
    id: UUID = pk(default_factory=uuid4)
    amount: Decimal
```

<!-- doctest: skip reason="fragment: Price is defined outside this block" -->
```python
# inside an async operation
# every backend
cheap = await Price.filter(amount=Decimal("9.99"))
# not SQLite
ordered = await Price.filter(amount__gte=Decimal("5")).order_by("amount")
```

* A filter value is a `Decimal`, an `int` or a numeric string; a `float`, a
  `bool`, `NaN`, an infinity or `contains` raises `FieldError`.
* `decimal(65,30)` bounds MySQL and MariaDB to 35 digits before the point;
  PostgreSQL `numeric` is unbounded.
* SQLite reads legacy `INTEGER` values exactly as `Decimal`. For example,
  `9007199254740993` reads as `Decimal("9007199254740993")`. A stored `REAL`
  raises `FieldError` on model reads because binary floating-point storage can
  lose decimal precision. `hinoki check --live` flags a legacy `DECIMAL` column
  for a `Decimal` field. Use a `TEXT` column for exact decimal storage.
* A table that already stores a `Decimal` as text on PostgreSQL or MySQL needs a
  reviewed migration that changes the column type.
* A generated CRUD list whose `@db.ordered_by` names a `Decimal` column takes the
  Python path on SQLite, where that ordering is refused.

## Table and display names

Hinoki derives the table name `<app>_<models>` and display names from the class.

| Model | Module | Table | Labels |
| --- | --- | --- | --- |
| `Invoice` | `notes.apps.billing.models` | `billing_invoices` | Invoice / Invoices |
| `LineItem` | `notes.apps.billing.models` | `billing_line_items` | Line item / Line items |
| `Note` | `notes.models` or `notes.models.note` | `notes_notes` | Note / Notes |
| `APIKey` | `notes.models` | `notes_api_keys` | API key / API keys |

The app is the package that holds the `models` module; a module without a
`models` segment uses its own last name. The plural is a small English rule:
consonant + `y` → `ies`; `s`, `x`, `z`, `ch`, `sh` → `es`; otherwise `s`. It
does not know irregular nouns (`Person` → `persons`).

| Override | Form |
| --- | --- |
| app part of the name | `class Invoice(Model, app="accounts")` |
| whole table name (never prefixed) | `@db.table("invoices")` |
| display names | `class Person(Model, label="Person", plural="People")` |

Pin the table name with `@db.table(...)` when a model already has migration
history and you rename the class or move its module: a changed derived name is
planned as a drop and a create, which the destructive-migration guard stops; it
is never a rename. The optional `HNK-DB-001` rule
(`Models.require_explicit_table`) requires every matching model to pin it.

Names must be portable ASCII of at most 63 characters. A derived name that is
rejected (`sqlite_…`, `hinoki_migrations`, non-ASCII such as `class Café`) does
not stop the class from being defined: `@db.table("cafes")` can still name it.
Without one, the error is raised when the model is first used (query, write,
migration plan, project or admin registration, or a foreign key to it).

## Model field constraints and validators

`field()` can also check values before every ORM write. Use
`constraints=Field(...)` for built-in checks and `validators=(...)` for
synchronous application rules:

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
from hinoki import Field


def no_padding(value: str) -> None:
    if value != value.strip():
        raise ValueError("surrounding whitespace is not allowed")


class Product(Model):
    id: UUID = pk(default_factory=uuid4)
    sku: str = field(
        max_length=32, constraints=Field(min_length=3, pattern=r"[A-Z0-9-]+")
    )
    weight_kg: float = field(constraints=Field(gt=0))
    name: str = field(max_length=120, validators=(no_padding,))
```

* **When.** Immediately before inserts and ORM updates, filtered bulk updates
  included; never on construction, assignment or reads. Invalid declarations
  fail when the class is created.
* **Checks.** String and list lengths, patterns, membership, numeric bounds
  on `int`, `float` and `Decimal` (a `NaN` or infinite `Decimal` is refused),
  and `multiple_of` on `int` and `Decimal`. `strip`, `lower` and `upper`
  normalize a `str` before the other checks, and the normalized text is what
  is written (an instance being saved gets it too). A JSON column
  (`dict[...]`, `list[dict[...]]`) takes no built-in checks; validators still
  run on it.
* **Failure.** `ModelValidationError`, before any SQL, with `details` holding
  each field's `path`, `code` and `message`. In a request it becomes the
  standard 422 response, unless an [`app.error_handler`](https://hinoki.caspel.dev/dev/errors.md#exceptions-you-cannot-change)
  for it is registered; the admin shows the messages.
* **Validators** are synchronous, raise `ValueError` to refuse, perform no I/O
  and do not change the value. Rules about other rows, permissions or current
  state belong in an operation.

These checks protect CLI, admin and direct ORM writes; a `Schema` still
validates HTTP input first ([validate input](https://hinoki.caspel.dev/dev/schema-validation.md)). Database
constraints remain authoritative.

## Share fields: abstract models and mixins

An abstract model has no table: it is not migrated, cannot be queried and only
exists to be subclassed.

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
class Keyed(Model, abstract=True):
    id: UUID = pk(default_factory=uuid4)


@db.timestamps()
@db.ordered_by("-updated_at")
class Tracked(Model, abstract=True):
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now, index=True)


class Article(Keyed, Tracked):
    title: str = field(max_length=120)
```

`Article` has `created_at`, `updated_at`, `id` and `title`, is ordered by
`-updated_at`, indexes `updated_at` and refreshes it on every update.
`Tracked.all()` raises `ModelError`.

* `abstract=True` is not inherited; an abstract model needs no primary key, a
  table model needs exactly one, its own or inherited.
* **Options** from abstract bases are inherited: all `@db.unique` and
  `@db.indexed`, the order and timestamp column of the first base that sets
  one, a soft-delete option, and status tracks. A decorator on the subclass
  *replaces* that kind of option. A
  `field(index=True)` index belongs to its column and is dropped when a subclass
  redeclares the column without it. Constraint names are not inherited: an
  abstract model cannot use `@db.unique(..., name=...)`.
* **Plain mixins** (non-model classes) contribute annotated fields and methods;
  `ClassVar` annotations are not fields. Type checkers do not see mixin fields
  as constructor arguments: prefer an abstract model.
* **Conflicting types.** Two bases giving one field different types are refused
  unless the class redeclares the field.
* **Subclassing a table model** copies its columns into a separate, unrelated
  table; no join, no shared rows, no inherited options.
* **Column order** follows dataclass rules: model bases (last listed first),
  then mixins, then the class's own fields.

A foreign key in an abstract model needs a per-subclass reverse name; see
[relations](https://hinoki.caspel.dev/dev/relations.md#foreign-keys-in-abstract-models-and-mixins).

## Lifecycle utilities

`UUIDModel`, `TimestampedModel` and `SoftDeleteModel` are composable abstract
bases. Their columns remain ordinary typed fields and are included in
`table_state()` and migration plans. `UUIDModel` supplies a UUIDv4 primary key
(`id: UUID = uuid_pk()`); `TimestampedModel` supplies `created_at` and
`updated_at`; `SoftDeleteModel` supplies an indexed nullable `deleted_at`
column.

For configurable UUID primary keys, use `uuid_pk()`: it defaults to UUIDv4,
accepts `version=7` (time-ordered RFC 9562 UUIDv7 from
[`hinoki.utils.uuid7`](https://hinoki.caspel.dev/dev/utilities.md#uuidv7), also exported as
`hinoki.orm.uuid7`; on Python 3.14 and later it is `uuid.uuid7`), or any custom
`default_factory`. For opaque URL-safe identifiers or share codes, use
`urlsafe_token(nbytes=32, unique=True)` — values are generated by Rust's CSPRNG
(`hinoki.core.make_token`) and validated against `^[A-Za-z0-9_-]+$`. For
authentication secrets (password reset tokens, API keys, sessions), store a
hash instead of a raw token column.

```python
from datetime import datetime
from uuid import UUID

from hinoki import db
from hinoki.orm import (
    Model,
    SoftDeleteModel,
    TimestampedModel,
    UUIDModel,
    field,
    urlsafe_token,
    uuid_pk,
)
from hinoki.utils import utc_now


class Document(UUIDModel, TimestampedModel, SoftDeleteModel):
    title: str
    share_token: str = urlsafe_token()


@db.track_status("status", changed_at="status_changed_at")
class Order(Model):
    id: UUID = uuid_pk(version=7)
    status: str = "draft"
    status_changed_at: datetime = field(default_factory=utc_now)
```

`@db.soft_delete(column="archived_at", clock=...)` and
`@db.track_status(field="state", changed_at="state_changed_at", clock=...)`
can use custom declared columns. Decorators validate columns and types when the
model is registered; tracked status decorators can be stacked. The supplied
clock is used for managed timestamps, otherwise the model's
`@db.timestamps(clock=...)` clock is used.

On a soft-delete model, `all()`, `filter()` and model lookups see live rows
only. `with_deleted()` includes every row and `only_deleted()` selects deleted
rows. Instance `asoft_delete()` / `soft_delete()` and `arestore()` / `restore()`
run normal save hooks. `is_deleted` reports the instance state. These methods
are idempotent; unsaved instances are refused. `previous(name)` returns the
stored value (or `UNSET` on a new instance), and `changed_fields` lists fields
that differ from the last snapshot.

Status tracking updates its timestamp only when an instance save actually
changes the tracked value; an explicit timestamp value is preserved. A bulk
`QuerySet.aupdate()` is a single SQL statement and cannot compare old values, so
it updates the timestamp whenever the tracked field is included in `values`,
even when the supplied status equals the current value.

Soft deletion is an `UPDATE`; database `ON DELETE CASCADE` and `RESTRICT`
actions apply only to physical `ahard_delete()` calls. Ordinary `unique=True`
and `@db.unique(...)` constraints continue to include soft-deleted rows. A
partial unique index for live rows needs a custom SQL migration.

## Relate models through a link table

`many_to_many(...)` is a class attribute, not a column: the model keeps its own columns and Hinoki generates (or adopts) a bridge model that holds the links.

<!-- doctest: skip reason="fragment: Model is defined outside this block" -->
```python
# notes/apps/billing/models.py (continued)
class Label(Model):
    id: UUID = pk(default_factory=uuid4)
    name: str = field(max_length=40)


class Memo(Model):
    id: UUID = pk(default_factory=uuid4)
    labels: ClassVar[ManyToMany[Label]] = many_to_many(Label, related_name="memos")
```

`Memo.__bridges__` lists the generated bridge model, `MemoLabels` on the table `<memo table>_labels`; `@db.table` on `Memo` names the bridge after the new table (set it before the first migration: later table changes are not planned as renames, see [migrations](https://hinoki.caspel.dev/dev/migrations.md#bridge-tables-of-many-to-many-relations)). Declaration, link writes, scopes and limits are in [relations](https://hinoki.caspel.dev/dev/relations.md#many-to-many).

## See also

- [Model options](https://hinoki.caspel.dev/dev/model-options.md)
- [Query and write rows](https://hinoki.caspel.dev/dev/queries.md)
- [Relations](https://hinoki.caspel.dev/dev/relations.md)
- [Migrations](https://hinoki.caspel.dev/dev/migrations.md)
