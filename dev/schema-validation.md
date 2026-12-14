# Validate input

A `Schema` validates in three stages: Rust checks types and `Field(...)`
constraints, then `@field_normalize` canonicalizes values, then
`@field_check` and `@object_check` reject what the rules forbid. All failures
are returned together in `errors.ValidationError.details`, and a request
answers 422.

## Built-in and custom validation

```python
# notes/apps/accounts/schemas.py
from typing import Annotated

from hinoki import Field, Schema
from hinoki.schema import Invalid, field_check, field_normalize, object_check

Username = Annotated[str, Field(min_length=3, max_length=32, pattern=r"[a-z0-9_]+")]


class Registration(Schema):
    username: Username
    email: Annotated[str, Field(format="email", max_length=254)]
    password: Annotated[str, Field(min_length=12, max_length=128)]
    confirmation: Annotated[str, Field(max_length=128)]

    @field_normalize("email")
    def lowercase_email(self, value: str) -> str:
        return value.lower()

    @field_check("password")
    def reject_common_password(self, value: str) -> None:
        if value.lower() in {"password12345", "qwerty123456"}:
            raise Invalid("common_password", "choose a less common password")

    @object_check
    def passwords_match(self) -> None:
        if self.password != self.confirmation:
            raise Invalid(
                "password_mismatch", "passwords do not match", path="confirmation"
            )
```

| Tool | Runs | Use for |
| --- | --- | --- |
| `Field(...)` | first, in Rust | lengths, `pattern`, numeric bounds, `one_of`, `format` (`email`, `url`, `slug`, `hex_color`) |
| `Field(strip=, lower=, upper=)` | before every other check | trimming and case folding of `str` |
| `@field_normalize("f")` | after structural validation | typed canonical form; the result is checked against the same constraints |
| `@field_check("f")` | after normalization | rejecting one value |
| `@object_check` | after field checks | rules across fields |

* Checks raise `Invalid(code, message, path=...)` and return `None`; a
  non-`None` return or an `async` method is a programming error.
* Normalizers are typed synchronous methods returning `str`; they cannot
  reject input or rescue a value that failed structural validation.
* All three run for `Schema.validate(...)`, `Schema(...)` and `from_model()`.
  They never run on a `Model`: model writes have their own
  [constraints and validators](https://hinoki.caspel.dev/dev/models.md#model-field-constraints-and-validators).
* No I/O and no side effects. Rules that depend on current data belong in an
  operation.

## Normalize text

<!-- doctest: continue -->
```python
class Signup(Schema):
    handle: Annotated[str, Field(strip=True, lower=True, min_length=3, max_length=32)]


Signup.validate({"handle": "  AbC "}).handle  # "abc"
```

`strip` removes what `str.strip()` removes; `lower` and `upper` follow
`str.lower()`/`str.upper()`. Constraints see the normalized text, and a custom
normalizer receives it. Only `str` fields accept these options; `lower` and
`upper` together, or a `one_of` value the normalization would change, raise
`RegistrationError`. Results are the same on both lanes and for direct
construction. The OpenAPI document describes the constraints, not the
normalization.

## Reshape input with `@before_validate`

<!-- doctest: continue -->
```python
from typing import Any

from hinoki.schema import before_validate


class Profile(Schema):
    display_name: Annotated[str, Field(max_length=80)]

    @before_validate
    @classmethod
    def accept_legacy_name(cls, data: dict[str, Any]) -> dict[str, Any]:
        if "name" in data and "display_name" not in data:
            rest = {key: value for key, value in data.items() if key != "name"}
            return {**rest, "display_name": data["name"]}
        return data


assert Profile.validate({"name": "Ada"}).display_name == "Ada"
```

* Runs on the decoded mapping before structural validation, on this schema and
  every nested one, on both lanes; base-class hooks first.
* The data is untrusted: check types first. It is a shallow copy; replace
  nested values instead of mutating them. Synchronous, no I/O.
* `Invalid(...)` answers 422; `KeyError`, `TypeError`, `ValueError`,
  `IndexError` or `AttributeError` answer `invalid_input`, not 500.
* A plain union of schemas with such a hook is refused: use a
  [discriminated union](https://hinoki.caspel.dev/dev/schema-collections.md#discriminated-unions). On a
  plain method the decorator raises `RegistrationError`.

## Read loose input: `coerce=LAX`

JSON bodies are strict: `"5"` is not an `int` and `"yes"` is not a `bool`. A client that sends loosely typed values (an older backend, a form posted as JSON) can be accepted by declaring a schema lax. Declare it once on a project base class; subclasses inherit the config:

```python
# notes/apps/common/schemas.py
from datetime import datetime

from hinoki import Schema
from hinoki.schema import Coerce, SchemaConfig, SchemaExtra


class Compat(Schema, config=SchemaConfig(coerce=Coerce.LAX, extra=SchemaExtra.IGNORE)):
    """Base of every request schema that reads loose input."""


class AccessIn(Compat):
    count: int  # "5", " 5 " and 5.0 are accepted; 5.5 is refused
    enabled: bool  # "yes", "on", "t", "y", "1" and 1 are accepted
    when: datetime  # "2026-03-01" is midnight UTC
```

The rules are a fixed list (pydantic's lax table):

| Declared | Also accepted |
| --- | --- |
| `int` | text with an optional sign (surrounding space trimmed), a float with no fractional part |
| `float` | text |
| `bool` | `true`, `false`, `yes`, `no`, `on`, `off`, `t`, `f`, `y`, `n`, `1`, `0` in any case, and the integers `1` and `0` |
| `UUID` | any form of UUID text (plain hex, braces, `urn:uuid:`, upper case) |
| `datetime` | a bare date (`YYYY-MM-DD`), read as midnight UTC |

A number is never read as text, and a value that does not convert (`5.5` for an `int`, `"2"` for a `bool`) is refused with the usual `type` problem, whose `expected` and `got` let [`errors.pydantic_entries`](https://hinoki.caspel.dev/dev/errors.md#structured-validation-problems) answer `int_from_float` or `bool_parsing`. Text sources of a lax schema (a `Query[...]` schema, a form, XML) use the same rules instead of the strict ones.

Notes:

* Laxness is a property of the schema, not of the app: a schema is a contract shared by the docs, MCP and the admin. The base class is the per-project switch. Nested schemas keep their own config, and the OpenAPI schema of a lax class carries `x-hinoki-coerce: lax`.
* A plain scalar parameter (`limit: int`) stays strict; use `Query[LaxQuery]`, or [`query_coerce=Coerce.LAX`](https://hinoki.caspel.dev/dev/endpoints.md#read-loose-query-parameters) on the action, its group or the application, for loose query input.
* A lax schema does not take the one-pass JSON body reader or the GIL-free validator: `Schema.validate_json` returns `None` and the ordinary decode and validate run, with the coercion pass in front. `Schema(...)` stays strict, since lax is for input only. A generated `crud(...)` whose `read`, `create` or `update` schema is lax leaves the native plan with the reason `lax_schema`.
* A value of a `UUID`, `datetime` or `int` field inside a union is not coerced.

## Which lane runs what

Types and `Field(...)` constraints are checked in Rust on the Python-object
path and, for most schemas, on the GIL-free JSON path. The decorators are
Python callables: they run only on values that passed the Rust stage. Checks of
nested `Schema` values run through lists and dicts at any depth.

## One-pass JSON body

On Kiso, a JSON request body for a `Schema` parameter is read straight into
the instance's fields in Rust, without building the intermediate dict and list
tree. It applies to plain schemas: strings, integers, floats, booleans, lists
and nested `Schema` fields with length and numeric bounds, without `pattern`,
`normalize`, `one_of`, collections, `@before_validate` or checks. Anything else
runs the lane above on the same bytes, so the result and the error messages
(`path`, `code`, `message`) are the same either way: the one-pass reader
declines every invalid body and every unusual input (duplicate or unknown keys,
escapes in keys, NUL, lone surrogates, integers beyond 64 bits, nesting of 100
levels or more) and never reports an error itself.

`Schema.validate_json(raw)` exposes it: it returns the instance, or `None`
when the ordinary `core.decode_json` and `Schema.validate` must run.

```python
from hinoki import Schema


class Ticket(Schema):
    title: str
    seats: int


Ticket.validate_json(b'{"title": "Opera", "seats": 2}')  # a Ticket
Ticket.validate_json(b'{"title": "Opera"}')  # None: validate() reports it
```

### What a problem reports

A `ValidationError` lists `ErrorDetail(path, code, message)` entries. The native validator also fills `expected` and `got` for a `type` problem (`expected="int"`, `got="string"` for `"x"` in an `int` field) and `ctx` for a broken bound (`{"ge": 1}`, `{"max_length": 50}`), without ever copying the rejected value. These fields are not in the default `422` body; an [`error_formatter`](https://hinoki.caspel.dev/dev/errors.md#structured-validation-problems) reads them from `ErrorEvent.problems`. A `null` for a non-nullable field is the separate code `null`, and a missing field is `required`.

```python
from hinoki import Schema, errors


class Counted(Schema):
    count: int


try:
    Counted.validate({"count": "x"})
except errors.ValidationError as exc:
    (problem,) = exc.details
    print(problem.code, problem.expected, problem.got)  # type int string
```

### Native constructor and `validate`

For the same plain schemas, `Schema(...)`, `Schema.validate(data)`,
`Schema.validate_text(data)`, `instance.replace(...)` and `instance.dump()` run
in Rust: the arguments are checked and written to the slots without a Python
frame, defaults and `default_factory` values included. The result, the
exceptions and `dump(exclude_unset=True)` are the same as on the Python path.
Anything the plan does not vouch for (positional arguments, a value of a
subclass type, an unknown or missing argument, a class that overrides
`_validate_instance`, a `validate` of its own, or a graph with checks,
normalizers or `@before_validate`) runs the ordinary Python code. A
`default_factory` whose result is rejected may be called a second time by that
fallback. `Schema.validate(data)` reads a plain `dict` (and nested dicts and
lists of plain schemas) straight into the slots; a dict it does not fully
recognise, for instance with an unknown key, goes through the general validator.
`copy.copy`, `copy.deepcopy` and pickling of an instance also run in Rust over
the slots; a class that defines `__copy__`, `__deepcopy__`, `__reduce__`,
`__reduce_ex__` or `__getstate__` itself keeps its own.

### Where fields live

A `Schema` subclass keeps its fields in `__slots__` (the instance still has a
`__dict__` for attributes you set yourself), which lets Rust fill them without a
lookup per field. Consequences: field values are not in `vars(instance)`. A class can
combine only one base that declares fields with slots; declare the others with
`slots=False`:

<!-- doctest: continue -->
```python
class Audited(Schema, slots=False):
    created_by: str


class Ticket(Audited):
    title: str
```

Without it, two field-bearing bases raise a `RegistrationError` that names
`slots=False`.

`Schema` has its own metaclass, so a schema cannot also inherit from a class
whose metaclass is `abc.ABCMeta` (`abc.ABC`, a `Protocol`): Python reports a
metaclass conflict. Keep such a base out of the schema's bases.

## Fields that hold `ui` blocks

A field typed `ui.Block`, `ui.Children`, or a `list`, `tuple` or `Sequence` of `ui.Block` (alone or in a union, optionally with `None`) holds Python objects that have no JSON form. A [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md#a-component-is-a-schema) checks those values when it is built and keeps a list as a tuple. A schema that holds such a field at any depth is Python-only: `validate` and `validate_json` raise `TypeError` (`Card holds ui.Block fields (body); build it in Python, it cannot be read from JSON`), and a route that reads or returns it is refused when it registers. A block field takes no `Field(...)` constraints. OpenAPI document generation raises `RegistrationError` if it reaches such a schema, including through an error's `details_schema`. An MCP tool built from the OpenAPI document reports the same error.

## Text that cannot be stored

A string or dict key containing NUL (`\u0000`) is refused with `nul` or
`key_nul` on both lanes, after the length checks and before `pattern`:
PostgreSQL cannot store NUL in `text`. A string that is not valid Unicode (a
lone surrogate) is refused with `type`.

## See also

- [Schemas](https://hinoki.caspel.dev/dev/schemas.md)
- [Errors](https://hinoki.caspel.dev/dev/errors.md): the 422 response body
- [Define models](https://hinoki.caspel.dev/dev/models.md#model-field-constraints-and-validators)
