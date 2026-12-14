"""Grouping of related actions under a common path prefix."""

from __future__ import annotations

import inspect
from collections.abc import Collection, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, ClassVar

from hinoki.access import Access
from hinoki.auth import Public
from hinoki.dberrors import DbErrors
from hinoki.errors import APIError, InputAnswer, InputErrors, RegistrationError
from hinoki.fields import UNSET, Unset
from hinoki.routing import (
    ROUTE_ATTR,
    ActionDefaults,
    Route,
    apply_defaults,
    merge_defaults,
    refuse_group_operation_id,
    route_of,
)
from hinoki.schemaconfig import Coerce
from hinoki.websocket import WS_ATTR, WebSocketRoute, websocket_of

if TYPE_CHECKING:
    from datetime import date

    from hinoki.http.cors import Cors
    from hinoki.idempotency import Idempotency
    from hinoki.renderers import Renderer

__all__ = ["API"]


class API:
    """Base class for a resource: several methods, standard or custom.

    ``class Posts(API, path='/posts')``. Instances hold no per-request state;
    methods declared with ``@http.get``/``@http.post``/... become actions.

    ``access``, ``atomic``, ``errors``, ``tags``, ``cors``, ``include_in_schema``,
    ``deprecated``, ``head``, ``renderers``, ``input_errors``, ``forbidden_query``
    and ``query_coerce`` are defaults for the actions of the class, with the
    meaning they have on a ``RouteGroup``:
    ``class Posts(API, path='/posts', access=staff, atomic=True)``.
    ``operation_id`` is refused, as on a ``RouteGroup``.
    A subclass inherits them and a keyword it passes replaces that one default.
    """

    prefix: ClassVar[str] = ""
    __action_defaults__: ClassVar[ActionDefaults] = ActionDefaults()

    def __init_subclass__(  # noqa: PLR0913
        cls,
        path: str | None = None,
        *,
        access: Access | Public | Unset | None = UNSET,
        atomic: bool | Unset = UNSET,
        errors: Sequence[type[APIError]] | Unset = UNSET,
        tags: Sequence[str] | Unset = UNSET,
        cors: Cors | Unset | None = UNSET,
        include_in_schema: bool | Unset = UNSET,
        deprecated: bool | date | Unset = UNSET,
        operation_id: None = None,
        idempotent: Idempotency | Unset | None = UNSET,
        head: bool | Unset = UNSET,
        input_errors: InputErrors | InputAnswer | None = None,
        db_errors: DbErrors | None = None,
        forbidden_query: Collection[str] | Unset = UNSET,
        query_coerce: Coerce | None = None,
        renderers: Sequence[Renderer] | Unset = UNSET,
        **kwargs: object,
    ) -> None:
        super().__init_subclass__(**kwargs)
        refuse_group_operation_id(cls.__name__, operation_id)
        inherited = merge_defaults(
            cls.__name__,
            (b.__action_defaults__ for b in cls.__bases__ if issubclass(b, API)),
        )
        cls.__action_defaults__ = inherited.updated(
            cls.__name__,
            access=access,
            atomic=atomic,
            errors=errors,
            tags=tags,
            cors=cors,
            include_in_schema=include_in_schema,
            deprecated=deprecated,
            idempotent=idempotent,
            head=head,
            input_errors=input_errors,
            db_errors=db_errors,
            forbidden_query=forbidden_query,
            query_coerce=query_coerce,
            renderers=renderers,
        )
        if path is None:
            return  # inherit the parent's prefix
        if path and (not path.startswith("/") or path.endswith("/")):
            raise ValueError(
                f"{cls.__name__}: path must start with '/' and not end with '/': "
                f"{path!r}"
            )
        cls.prefix = path

    @classmethod
    def routes(cls) -> list[Route]:
        """Routes of this class with the prefix applied, in definition order.

        Members are resolved by name, most derived class first, so an override
        without a decorator removes the inherited route.
        """
        found: list[Route] = []
        for name in cls.member_names():
            route = cls.declared_route(name, inspect.getattr_static(cls, name))
            if route is not None:
                found.append(cls.mount(route))
        return found

    @classmethod
    def websockets(cls) -> list[WebSocketRoute]:
        """``@http.websocket`` methods with the prefix applied, in definition
        order; the class is created without arguments for each connection."""
        found: list[WebSocketRoute] = []
        for name in cls.member_names():
            member = inspect.getattr_static(cls, name)
            if isinstance(member, staticmethod | classmethod):
                continue  # declared_route already refused a decorated one
            declared = websocket_of(member)
            if declared is not None:
                path = cls.mounted_path(declared.path)
                placed = replace(declared, path=path, owner=cls)
                if (
                    not placed.access_explicit
                    and cls.__action_defaults__.access is not None
                ):
                    placed = replace(placed, access=cls.__action_defaults__.access)
                found.append(placed)
        return found

    @classmethod
    def member_names(cls) -> list[str]:
        """Member names, most derived class first, so an override without a
        decorator removes the inherited action."""
        return list(
            dict.fromkeys(n for klass in reversed(cls.__mro__) for n in vars(klass))
        )

    @classmethod
    def declared_route(cls, name: str, member: object) -> Route | None:
        if isinstance(member, staticmethod | classmethod):
            # the decorator sits above it, or below it
            declared = hasattr(member, ROUTE_ATTR) or hasattr(member, WS_ATTR)
            inner = member.__func__
            if declared or route_of(inner) is not None or websocket_of(inner):
                raise RegistrationError(
                    f"{cls.__name__}.{name}: route decorators go on plain methods, "
                    "not staticmethod/classmethod"
                )
            return None
        return route_of(member)

    @classmethod
    def mount(cls, route: Route) -> Route:
        """The route as this class serves it: prefixed, owned and with the class
        defaults filled in for what the action did not state."""
        return apply_defaults(cls.place(route), cls.__action_defaults__)

    @classmethod
    def place(cls, route: Route) -> Route:
        return replace(route, path=cls.mounted_path(route.path), owner=cls)

    @classmethod
    def mounted_path(cls, path: str) -> str:
        is_root = path == "/" and cls.prefix
        return cls.prefix + ("" if is_root else path)
