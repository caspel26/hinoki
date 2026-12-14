"""Optional and constrained scalar query parameters of a handler.

``q: str | None = None`` is a plain scalar with a default. A ``Field(...)`` on
one is enforced by a private ``Schema`` with a single field, so that a
constraint answers like the same field of a ``Query[Schema]``. Text is still
converted like any other scalar parameter, before the constraints run.
"""

from __future__ import annotations

import dataclasses
import types
import typing
from collections.abc import Callable
from typing import Annotated, Any, cast
from uuid import UUID

from hinoki.errors import ErrorDetail, RegistrationError, ValidationError
from hinoki.fields import FieldInfo
from hinoki.schema import Schema
from hinoki.schemaconfig import Coerce, SchemaConfig

VALUE = "value"
OPTIONAL_ARMS = 2
UNIONS = (typing.Union, types.UnionType)
LAX = SchemaConfig(coerce=Coerce.LAX)
MAX_LAX_TEXT = 128  # longer text is left to the strict converter to refuse


class _LaxInt(Schema, config=LAX):
    value: int


class _LaxFloat(Schema, config=LAX):
    value: float


class _LaxBool(Schema, config=LAX):
    value: bool


class _LaxUUID(Schema, config=LAX):
    value: UUID


LAX_SCHEMAS: dict[object, type[Schema]] = {
    int: _LaxInt,
    float: _LaxFloat,
    bool: _LaxBool,
    UUID: _LaxUUID,
}


def lax_converter(
    annotation: object, strict: Callable[[str], object]
) -> Callable[[str], object]:
    """``strict``, falling back to what a lax ``Schema`` field of
    ``annotation`` reads (``" 5 "``, ``"+5"``, ``"TRUE"``, a UUID in any
    form); text neither reads raises ``ValueError`` as ``strict`` does."""
    schema = LAX_SCHEMAS.get(annotation)
    if schema is None:
        return strict

    def convert(raw: str) -> object:
        try:
            return strict(raw)
        except ValueError:
            if len(raw) > MAX_LAX_TEXT:
                raise
        try:
            return getattr(schema.validate({VALUE: raw}), VALUE)
        except ValidationError:
            raise ValueError(raw) from None

    return convert


def optional_arm(annotation: object) -> object | None:
    """``X`` of ``X | None``, or ``None`` for any other annotation."""
    if typing.get_origin(annotation) not in UNIONS:
        return None
    arms = typing.get_args(annotation)
    others = [arm for arm in arms if arm is not type(None)]
    return others[0] if len(arms) == OPTIONAL_ARMS and len(others) == 1 else None


def field_marks(hint: object) -> list[FieldInfo]:
    """Every ``Field(...)`` of ``Annotated[X, ...]``, ``Annotated[X, ...] | None``
    and ``Annotated[X | None, ...]``, the innermost first."""
    if typing.get_origin(hint) is Annotated:
        base, *metadata = typing.get_args(hint)
        own = [mark for mark in metadata if isinstance(mark, FieldInfo)]
        return [*field_marks(base), *own]
    inner = optional_arm(hint)
    return [] if inner is None else field_marks(inner)


def refuse_field_default(where: str, name: str, default: object) -> None:
    """``q: str = Field(...)`` would hand the ``Field`` itself to the handler."""
    if isinstance(default, FieldInfo):
        raise RegistrationError(
            f"{where}: parameter {name!r} has `Field(...)` as its default; write "
            f"`{name}: Annotated[str, Field(max_length=50)] | None = None`, with "
            "the type and default you need"
        )


def constraint_schema(
    where: str, name: str, base: Any, marks: list[FieldInfo]
) -> type[Schema]:
    """The one-field ``Schema`` that checks the converted value of ``name``."""
    if any(
        mark.alias or mark.discriminator or mark.default_factory is not None
        for mark in marks
    ):
        raise RegistrationError(
            f"{where}: `Field(...)` on the query parameter {name!r} cannot set "
            "alias, discriminator or default_factory; declare it as a field of a "
            "`Schema` and take it as `Query[Schema]`"
        )
    annotation = Annotated[(base, *marks)]

    def body(namespace: dict[str, Any]) -> None:
        namespace["__module__"] = __name__
        namespace["__annotations__"] = {VALUE: annotation}

    try:
        schema = cast(
            "type[Schema]",
            types.new_class(f"QueryParameter_{name}", (Schema,), exec_body=body),
        )
        schema.specs()
    except RegistrationError as exc:
        raise RegistrationError(f"{where}: query parameter {name!r}: {exc}") from exc
    return schema


def check_value(schema: type[Schema], name: str, value: object) -> object:
    """``value`` as the constraints of ``schema`` leave it (a ``strip`` or
    ``lower`` applies), or the problems under the parameter's name."""
    try:
        checked = schema.validate({VALUE: value})
    except ValidationError as exc:
        raise ValidationError([renamed(item, name) for item in exc.details]) from None
    return getattr(checked, VALUE)


def check_default(where: str, schema: type[Schema], name: str, default: object) -> None:
    """Refuse a default that its own ``Field(...)`` rejects or rewrites: it
    reaches the handler and the OpenAPI document as written."""
    wire = str(default) if isinstance(default, UUID) else default
    try:
        checked = check_value(schema, name, wire)
    except ValidationError as exc:
        problems = "; ".join(item.message for item in exc.details)
        raise RegistrationError(
            f"{where}: the default {default!r} of the query parameter {name!r} "
            f"{problems}; change the default or the `Field(...)`, or write "
            "`| None = None`"
        ) from None
    if checked != default:
        raise RegistrationError(
            f"{where}: the `Field(...)` of the query parameter {name!r} reads its "
            f"default {default!r} as {checked!r}; write that as the default"
        )


def renamed(detail: ErrorDetail, name: str) -> ErrorDetail:
    return dataclasses.replace(detail, path=name, loc=("query", name))
