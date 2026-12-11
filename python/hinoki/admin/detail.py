"""Detail pages declared as classes: one row's read-only admin page."""

from __future__ import annotations

import inspect
import typing
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import ClassVar

from hinoki.admin.pages import Block, Details, Page, PageRequest, Section
from hinoki.errors import RegistrationError
from hinoki.orm import Model, QuerySet
from hinoki.ui.blocks import Cell


class DetailPage[M: Model]:
    """One row's read-only admin page. Decorate a subclass with
    ``@site.detail(Model)``: the admin serves it at ``<admin>/<slug>-detail/{key}``,
    reads the row through ``page.row`` (the registered ``ModelAdmin``'s scope, soft
    delete, grants and ``can``) and answers 404 for a row the caller may not view.
    Hinoki creates the class with no arguments for every request; keep ``self``
    empty."""

    title: ClassVar[str] = ""
    """The page title; empty means the model's class name."""
    root: ClassVar[str] = ""
    """The URL segment, set by ``@site.detail``: link with
    ``page.admin_url(PostPage.root, str(post.id))``."""

    def narrow(self, rows: QuerySet[M], /) -> QuerySet[M]:
        """Add to the row's query: ``select_related``, ``prefetch_related`` or
        filters. It may only add; returning another query is a ``TypeError``."""
        return rows

    def fields(self, row: M, /) -> Mapping[str, Cell]:
        """The labelled values shown in the ``Details`` card. Required; no I/O."""
        raise NotImplementedError  # @site.detail refuses a class without its own

    def subtitle(self, row: M, /) -> str:  # noqa: ARG002 - a hook to override
        """Text under the page title."""
        return ""

    async def blocks(
        self,
        page: PageRequest[None],  # noqa: ARG002 - a hook to override
        row: M,  # noqa: ARG002
        /,
    ) -> Sequence[Block]:
        """Blocks after the details card: related tables (``page.rows``) and
        buttons (``page.button``). A button checks no permission: show it only to
        callers who may use it."""
        return ()

    async def render(self, page: PageRequest[None], row: M, /) -> Page:
        """The whole page. Override it only to change the layout."""
        card = Section("Details", Details(self.fields(row)))
        return Page(card, *await self.blocks(page, row), subtitle=self.subtitle(row))


HOOKS_ARE_ASYNC = {
    "narrow": False,
    "fields": False,
    "subtitle": False,
    "blocks": True,
    "render": True,
}


def declared_model(
    cls: type, bound: Mapping[object, object] | None = None
) -> type[Model] | None:
    """The model a class or one of its bases gives to ``DetailPage[...]``,
    following the type parameters of generic bases."""
    for base in cls.__dict__.get("__orig_bases__", cls.__bases__):
        origin = typing.get_origin(base) or base
        if not (isinstance(origin, type) and issubclass(origin, DetailPage)):
            continue
        given = tuple((bound or {}).get(each, each) for each in typing.get_args(base))
        found = model_given(origin, given)
        if found is not None:
            return found
    return None


def model_given(origin: type, arguments: tuple[object, ...]) -> type[Model] | None:
    """The model that ``origin[arguments]`` binds to ``DetailPage``."""
    if origin is not DetailPage:
        parameters = getattr(origin, "__parameters__", ())
        return declared_model(origin, dict(zip(parameters, arguments, strict=False)))
    found = arguments[0] if arguments else None
    if isinstance(found, type) and issubclass(found, Model):
        return found
    return None


def check_detail_class(cls: object, model: type[Model]) -> None:
    """Refuse at registration what could only fail on a request."""
    if not (isinstance(cls, type) and issubclass(cls, DetailPage)):
        raise RegistrationError(
            f"admin: @site.detail({model.__name__}) decorates a DetailPage class"
        )
    name = cls.__name__
    if "root" in vars(cls):
        raise RegistrationError(
            f"admin: {name} is already a detail page at {cls.root!r}"
        )
    declared = declared_model(cls)
    if declared is not None and declared is not model:
        raise RegistrationError(
            f"admin: {name} is a DetailPage[{declared.__name__}], not {model.__name__}"
        )
    if cls.fields is DetailPage.fields:
        raise RegistrationError(f"admin: {name} must define fields(self, row, /)")
    check_hooks(cls)
    try:
        inspect.signature(cls).bind()
    except TypeError:
        raise RegistrationError(
            f"admin: {name} must be creatable with no arguments"
        ) from None


def check_hooks(cls: type) -> None:
    for hook, wanted in HOOKS_ARE_ASYNC.items():
        if inspect.iscoroutinefunction(getattr(cls, hook)) is not wanted:
            rule = "must be async" if wanted else "must not be async"
            raise RegistrationError(f"admin: {cls.__name__}.{hook} {rule}")


def detail_handler[M: Model](
    cls: type[DetailPage[M]], model: type[M], slug: str
) -> Callable[[PageRequest[None], str], Awaitable[Page]]:
    """The page handler of ``cls``: read the row, then render it."""

    async def show_row(page: PageRequest[None], key: str) -> Page:
        view = cls()
        row = await page.row(model, key, slug=slug, narrow=view.narrow)
        return await view.render(page, row)

    return show_row
