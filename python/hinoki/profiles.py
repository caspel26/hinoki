"""Profiles: a named, auditable set of effects for porting an existing API.

A ``Profile`` is a frozen value passed to ``Hinoki(profile=...)``. Its fields are
the effects: some change the application (the error formatter and contract, the
response settings), others name the building blocks a declaration opts into (a
``Schema`` base, a ``FilterSet`` base, a pagination strategy, ``crud`` options).
An explicit ``Hinoki(...)`` argument wins over the profile, which wins over the
settings, which win over the built-in default. ``hinoki check`` lists every
effect. Nothing here runs unless an application passes a profile.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal

from hinoki.errors import (
    ErrorContract,
    ErrorFormatter,
    RegistrationError,
    checked_contract,
    checked_formatter,
)
from hinoki.filters import FilterSet
from hinoki.pagination import LimitOffsetPagination
from hinoki.schema import Schema
from hinoki.settings import CookieFormat, ResponseSettings

__all__ = [
    "Effect",
    "Profile",
]

Level = Literal["app", "declaration"]

# (id, field, level): the order ``hinoki check`` lists them in.
EFFECTS: tuple[tuple[str, str, Level], ...] = (
    ("E1", "error_formatter", "app"),
    ("E2", "error_contract", "app"),
    ("E3", "response", "app"),
    ("E4", "cookies", "app"),
    ("E5", "schema_base", "declaration"),
    ("E6", "filterset_base", "declaration"),
    ("E7", "pagination", "declaration"),
    ("E8", "crud_defaults", "declaration"),
)
EFFECT_FIELDS = tuple(name for _, name, _ in EFFECTS)


@dataclass(frozen=True, slots=True)
class Effect:
    """One row of ``Profile.effects()``: ``value`` is ``None`` when the profile
    does not set it (or ``without`` removed it)."""

    id: str
    field: str
    level: Level
    value: object


def describe(value: object) -> object:
    """A JSON-friendly text or mapping for an effect value, for the report."""
    if isinstance(value, Enum):
        return str(value.value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        value = {
            item.name: getattr(value, item.name) for item in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): describe(item) for key, item in value.items()}
    if isinstance(value, type) or callable(value):
        module = getattr(value, "__module__", "")
        return f"{module}.{getattr(value, '__qualname__', repr(value))}"
    return value


def shown(effect: Effect, *, separate_cookies: bool = True) -> object:
    """Describe an effect's value, omitting a cookie format reported separately."""
    value = describe(effect.value)
    if (
        effect.field == "response"
        and isinstance(value, dict)
        and (
            separate_cookies
            or value.get("cookie_format") == CookieFormat.STANDARD.value
        )
    ):
        return {k: v for k, v in value.items() if k != "cookie_format"}
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class Profile:
    """The effects of one porting profile (see the module docstring).

    ``replace(**effects)`` swaps effects, ``without(*names)`` removes them; both
    return a new profile and refuse a name that is not an effect.
    """

    name: str
    error_formatter: ErrorFormatter | None = None
    error_contract: ErrorContract | None = None
    response: ResponseSettings | None = None
    cookies: CookieFormat | None = None
    schema_base: type[Schema] | None = None
    filterset_base: type[FilterSet] | None = None
    pagination: LimitOffsetPagination | None = None
    crud_defaults: Mapping[str, object] | None = None
    removed: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ValueError("a profile needs a name")
        checked_formatter(self.error_formatter)
        checked_contract(self.error_contract)
        self.check("response", self.response, ResponseSettings)
        self.check("cookies", self.cookies, CookieFormat)
        self.check("pagination", self.pagination, LimitOffsetPagination)
        for name, base, root in (
            ("schema_base", self.schema_base, Schema),
            ("filterset_base", self.filterset_base, FilterSet),
        ):
            if base is not None and not (
                isinstance(base, type) and issubclass(base, root)
            ):
                raise TypeError(f"{name} must be a {root.__name__} subclass")
        if self.response is not None:
            self.response.validate()
        if self.crud_defaults is not None:
            object.__setattr__(
                self, "crud_defaults", MappingProxyType(dict(self.crud_defaults))
            )

    @staticmethod
    def check(name: str, value: object, kind: type) -> None:
        if value is not None and not isinstance(value, kind):
            raise TypeError(f"{name} must be a {kind.__name__}")

    @staticmethod
    def known(names: tuple[str, ...]) -> None:
        unknown = [name for name in names if name not in EFFECT_FIELDS]
        if unknown:
            raise ValueError(
                f"unknown profile effect {unknown}; "
                f"the effects are {list(EFFECT_FIELDS)}"
            )

    def replace(self, **effects: object) -> Profile:
        """This profile with some effects swapped for the values given."""
        self.known(tuple(effects))
        changes: dict[str, Any] = {**effects, "removed": self.removed - effects.keys()}
        return dataclasses.replace(self, **changes)

    def without(self, *names: str) -> Profile:
        """This profile with the named effects removed (they then follow the
        settings or the built-in default, and ``hinoki check`` lists them as
        ``removed``)."""
        self.known(names)
        changes: dict[str, Any] = {
            **dict.fromkeys(names),
            "removed": self.removed | frozenset(names),
        }
        return dataclasses.replace(self, **changes)

    def effects(self) -> tuple[Effect, ...]:
        """Every effect as a row, in the order ``hinoki check`` lists them."""
        return tuple(
            Effect(code, name, level, getattr(self, name))
            for code, name, level in EFFECTS
        )

    def app_effects(self) -> int:
        """How many application-level effects are set."""
        return sum(
            1 for e in self.effects() if e.level == "app" and e.value is not None
        )

    def resolved_response(
        self, from_settings: ResponseSettings | None
    ) -> ResponseSettings:
        """The response settings the application runs with: the profile's ``response``
        and ``cookies`` effects, or ``from_settings`` (default ``ResponseSettings()``)
        when the profile sets neither. Both set, with ``from_settings`` different
        from the default, is a ``RegistrationError``: nothing is merged silently."""
        if self.response is None and self.cookies is None:
            return from_settings or ResponseSettings()
        if from_settings is not None and from_settings != ResponseSettings():
            raise RegistrationError(
                f"settings.response is changed and profile {self.name!r} also sets the "
                "response; remove one: Profile.without('response', 'cookies') lets the "
                "settings decide"
            )
        response = self.response or ResponseSettings()
        if self.cookies is not None:
            response = dataclasses.replace(response, cookie_format=self.cookies)
        return response

    def report(self, overridden: frozenset[str] = frozenset()) -> dict[str, Any]:
        """What ``hinoki check`` prints: the name and, for every effect that is
        set, overridden by an argument or removed, its id, field, level, value and
        ``origin`` (``profile``, ``argument`` or ``removed``)."""
        rows: list[dict[str, Any]] = []
        for effect in self.effects():
            if effect.field in overridden:
                origin = "argument"
            elif effect.field in self.removed:
                origin = "removed"
            elif effect.value is not None:
                origin = "profile"
            else:
                continue
            rows.append(
                {
                    "id": effect.id,
                    "field": effect.field,
                    "level": effect.level,
                    "value": (
                        shown(effect, separate_cookies=self.cookies is not None)
                        if origin == "profile"
                        else None
                    ),
                    "origin": origin,
                }
            )
        return {"name": self.name, "effects": rows}


def checked_profile(profile: object) -> Profile | None:
    """``profile`` if it is ``None`` or a ``Profile``, else ``TypeError``."""
    if profile is None or isinstance(profile, Profile):
        return profile
    raise TypeError("profile must be a hinoki.profiles.Profile")
