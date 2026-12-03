"""Fields named like a ``Schema`` method.

``dataclass`` reads a field's default from the class attribute, which for a
name like ``fields`` is the inherited method, and it leaves a written default
there, over the method. For a class method the default is taken out of the way
while the dataclass is built and no class attribute is left behind: ``S.fields()``
stays the method and ``item.fields`` is the value. A method called on an
instance cannot be kept beside a value of the same name, so those names, and the
private ones the framework calls while a class is built, are refused.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from typing import TYPE_CHECKING

from hinoki.errors import RegistrationError
from hinoki.fields import FieldInfo

if TYPE_CHECKING:
    from hinoki.schema.base import Schema

CLASS_METHODS = frozenset(
    {
        "apply_default", "build_specs", "computed_fields", "fields", "from_model",
        "from_models", "is_generic", "native_schema", "specs", "validate",
        "validate_json", "validate_normalizers", "validate_text",
    }
)  # fmt: skip
INSTANCE_METHODS = ("dump", "replace", "to_dict")
PRIVATE_METHODS = (
    "_build_schema",
    "_validate_instance",
    "_validate_ordinary",
    "_validate_prepared",
)


def refusal(cls: type, name: str) -> RegistrationError:
    return RegistrationError(
        f"{cls.__name__}.{name}: field name conflicts with the Schema.{name}() "
        "method; rename the Python field and keep the wire name with an alias: "
        f'`{name.lstrip("_")}_value: Annotated[str, Field(alias="{name}")]`'
    )


def refuse_private_names(cls: type, annotations: Iterable[str]) -> None:
    for name in PRIVATE_METHODS:
        if name in annotations:
            raise refusal(cls, name)


def build_dataclass(cls: type[Schema], annotations: Iterable[str]) -> None:
    """Turn ``cls`` into its frozen dataclass, keeping its class methods."""
    shadowing = take_method_fields(cls, annotations)
    for name in annotations:
        if name not in shadowing:
            cls.apply_default(name)
    for name, declared in shadowing.items():
        setattr(cls, name, declared)
    dataclasses.dataclass(frozen=True, kw_only=True)(cls)
    uncover_methods(cls, shadowing)


def take_method_fields(cls: type, annotations: Iterable[str]) -> dict[str, object]:
    """Remove the written defaults of the fields named like a class method and
    return what ``dataclass`` has to be told about each of them."""
    taken: dict[str, object] = {}
    for name in annotations:
        if name not in CLASS_METHODS:
            continue
        written = cls.__dict__.get(name, dataclasses.MISSING)
        if written is not dataclasses.MISSING:
            delattr(cls, name)
        taken[name] = declared_field(cls, name, written)
    return taken


def declared_field(cls: type, name: str, written: object) -> object:
    """What the class body must hold for ``dataclass`` to read the field."""
    if isinstance(written, FieldInfo):
        refuse_default_constraints(cls, name, written)
        if written.default_factory is None:
            return dataclasses.field()
        return dataclasses.field(default_factory=written.default_factory)
    if isinstance(written, dataclasses.Field):
        return written
    return dataclasses.field(default=written)  # MISSING makes it required


def refuse_default_constraints(cls: type, name: str, info: FieldInfo) -> None:
    if info.constraints():
        raise RegistrationError(
            f"{cls.__name__}.{name}: constraints in Field(...) belong in "
            "Annotated[type, Field(...)], not in the default"
        )


def uncover_methods(cls: type, names: Iterable[str]) -> None:
    """Drop the class attributes ``dataclass`` wrote over the methods."""
    for name in names:
        if name in cls.__dict__:
            delattr(cls, name)
