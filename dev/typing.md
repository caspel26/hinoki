# Type checking Hinoki applications

Hinoki's public APIs use Python annotations so a type checker can catch mistakes in handlers, decorators and schema construction. The repository is checked with mypy in strict mode; other checkers and IDEs have not been evaluated systematically.

Run the project's check from its checkout:

```sh
uv run --locked mypy
```

In a project created by `hinoki new`, mypy is part of the `dev` dependency
group:

```sh
uv run mypy notes
```

## Typed surfaces

| Contract | Result |
| --- | --- |
| HTTP decorators | Preserve a handler's parameter and return types. `http.*` and `RouteGroup` methods share the same typed keyword options, so `atomic="yes"` or a misspelled keyword such as `stauts=201` is a type error. |
| `Schema` classes | Generated constructors check required, unknown and mistyped fields; `Field(default_factory=...)` preserves the value type. `@derive(...)` synthesizes fields at runtime, so declare explicit fields when you need static attribute checking on a public schema. |
| Application and route groups | `Hinoki.include`, `API` classes and `RouteGroup` provide typed declarations. Unknown include items fail at app construction. |
| Authentication context | Annotate a parameter as `Caller[User]` to receive the typed caller and application user. |
| Decorator composition | User decorators should preserve signatures with `functools.wraps`, `ParamSpec` and `TypeVar`. For standalone handlers the final decorated function is dispatched. With `RouteGroup`, put the HTTP decorator outermost so it captures the final sync or async wrapped handler. |

Hinoki separates three checks: a preserved handler signature for the type checker, statically known fields on explicitly annotated `Schema` classes, and registration-time validation of the route contract when `Hinoki` builds its routes.

## ORM method signatures and mypy plugin

Model construction and common instance operations are typed. The keyword arguments of the write methods (`acreate`, `create`, `aupdate`, `update`, `assign`, `aupdate_from`, `update_from`, `from_schema`, `aupdate_within`) and the plain `field=value` conditions of filter methods (`filter`, `exclude`, `aget`, `aget_or_none`, `aget_as`, `aget_or_none_as`, `adelete`, `get`, `get_or_none`, `get_as`, `get_or_none_as`, `delete`) are checked by an optional mypy plugin; without it a checker sees only broad keyword signatures and does not catch a misspelled field.

A project created by `hinoki new` enables it. In another project, enable it in `pyproject.toml`:

```toml
[tool.mypy]
plugins = ["hinoki.mypy_plugin"]
```

Or in `mypy.ini`:

```ini
[mypy]
plugins = hinoki.mypy_plugin
```

<!-- doctest: skip reason="fragment: Task is defined outside this block" -->
```python
from uuid import UUID, uuid4

from hinoki.orm import Model, field, pk


class Task(Model):
    id: UUID = pk(default_factory=uuid4)
    title: str = field(max_length=50)
    done: bool = False


async def example() -> None:
    task = Task(title="Write docs")  # constructor fields and values are checked
    await task.asave()
    await Task.acreate(
        titel="x"
    )  # with the plugin: Unexpected field "titel" for "Task"
    await Task.aget(
        title=3
    )  # with the plugin: incompatible type, expected "str | None"


async def find(title: str | None) -> Task | None:
    return await Task.filter(title=title).afirst()  # None means IS NULL: accepted
```

The plugin reports a keyword that is not a column of the model (error code `call-arg`) and a value whose type does not fit the column (`arg-type`), so `# type: ignore[arg-type]` silences one finding without hiding others. A filter condition also takes `None`, which matches `IS NULL` on any column, so an optional value such as `UUID | None` is accepted there; a write keeps the column's own type. It stays quiet for `Any` and `object` values, for unparameterized `type[Model]` helpers, for query expressions such as `F("views") + 1`, for lookups (`title__contains`) and for relation names, since reverse relations are not known statically. `returning` is accepted on the write methods.

Fields inherited from an abstract model are part of the checked constructor. Fields that come from a plain (non-model) mixin exist at run time but are not constructor arguments for a type checker; use an abstract model when you need them checked.

Without the plugin, use the constructor plus `asave()` for field-level checking on insertion. Runtime validation of model fields and database constraints applies either way. A dictionary unpacks into `acreate`, `create`, `aupdate` and `update` whatever its value type (`dict[str, str]`, `dict[str, object]`), and a `returning=` argument that is not a `bool` is not reported as an error.

The return types of the write methods are checked: `aupdate` returns the model, `aupdate_where` and `QuerySet.aupdate` a list of it, and with a literal `returning=False` each returns `int` ([writes that do not read the row back](https://hinoki.caspel.dev/dev/queries-writes.md#writes-that-do-not-read-the-row-back)). A `returning` value that is a plain `bool` gives the union of both. `acreate` and `insert` return the model either way. `QuerySet.aupdate` and `QuerySet.update` accept any `Mapping[str, Any]` (including `dict[str, str]` and `dict[str, object]`). Because a dictionary could hold `returning`, unpacking a `dict[str, str]` or `dict[str, object]` into `aupdate` or `update` gives the model or `int`, and so does a `returning=` that is not a `bool`; unpacking a `dict[str, Any]` (or `**kwargs: Any`) gives `Any`. Pass `returning=True` explicitly to get the model type.

For generic helpers over models that access a shared primary key such as `id`, bind the type variable to an abstract base such as `Keyed` ([generic helpers](https://hinoki.caspel.dev/dev/typing.md#generic-helpers)).

## Generic helpers

A `Model` does not promise a column called `id`: the primary key has whatever name and type the model gives it. A helper that reads it binds its type variable to an abstract base that declares it:

```python
from typing import Any
from uuid import UUID, uuid4

from hinoki.orm import Model, QuerySet, field


class Keyed(Model, abstract=True):
    id: UUID = field(primary_key=True, default_factory=uuid4)


class Ticket(Keyed, table="tickets"):
    title: str = field(max_length=40)


class Repository[M: Keyed]:
    def __init__(self, model: type[M]) -> None:
        self.model = model

    async def add(self, **values: Any) -> M:
        return await self.model.acreate(**values)

    async def change(self, **values: Any) -> M:
        return await self.model.aupdate(returning=True, **values)

    def ids(self, query: QuerySet[M]) -> list[UUID]:  # in a sync handler
        return [row.id for row in query.list()]


tickets = Repository(Ticket)
```

A type variable used in `QuerySet[M]` or `type[M]` is bounded by `Model` or a subclass (`[M: Model]`). A `QuerySet` is invariant, so a function that accepts the queries of every subclass is generic (`def count[M: Keyed](query: QuerySet[M])`) rather than annotated `QuerySet[Keyed]`. A queryset is not iterable: iterate `await query`, or `query.list()` in sync code.

## Error factories

`APIError(details=...)` takes a `Schema` (or a sequence of them), a list, a tuple or a mapping. A helper that builds errors forwards the same shape instead of narrowing it to one form, so callers can pass `["invalid date"]` or `{"__all__": ["duplicate"]}`:

```python
from collections.abc import Mapping
from typing import Any

from hinoki import errors


def contract_error(
    spec: tuple[str, str, int],
    details: list[Any] | Mapping[str, Any] | None = None,
) -> errors.APIError:
    code, message, status = spec
    return errors.APIError(message, code=code, status=status, details=details)


INVALID = ("022_001", "Payload not valid.", 400)
by_field = contract_error(INVALID, {"__all__": ["duplicate"]})
listed = contract_error(INVALID, ["invalid date"])
```

## Narrowing `Unset` fields

Partial update schemas use `X | Unset = UNSET`. Because `Unset` is a
single-member `Enum`, `is not UNSET` and `is UNSET` narrow `T | Unset` to `T`
and `Unset` natively in mypy (on both `if`/`else` branches and early returns):

```python
from hinoki import UNSET, Schema, Unset


class ItemPatch(Schema):
    title: str | Unset = UNSET


def apply_title(patch: ItemPatch) -> str | None:
    if patch.title is not UNSET:
        return patch.title.strip()  # narrowed to str
    return None
```

The Python package includes typing metadata, and the compiled `hinoki.core` module has a matching stub. See the [API reference](https://hinoki.caspel.dev/dev/reference/index.md) for the public signatures.
