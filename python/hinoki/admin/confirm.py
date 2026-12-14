"""Confirmation pages whose title and text are built from the rows they confirm.

``confirm=`` on ``@site.action`` and on a bulk action, and
``ModelAdmin.delete_confirmation``, may build the page from a ``ConfirmContext``.
The function runs only when the page is shown; the signed ``_confirmed`` token
binds the same subject, nonce, purpose and selection as for a fixed text, and a
POST never reads the text back.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

from hinoki.admin.parts import Refusal, Tone
from hinoki.auth import Caller
from hinoki.errors import NotFound
from hinoki.orm import Model, QuerySet
from hinoki.orm.context import database_var
from hinoki.parsers import UploadedFile
from hinoki.ui.blocks import Block, Details, Section, Table

if TYPE_CHECKING:
    from hinoki.admin.site import Site

log = logging.getLogger("hinoki.admin")

MAX_TITLE = 200
MAX_BODY = 2000
MAX_SUBMIT = 80
MAX_BLOCKS = 20
CONFIRM_ROWS = 200  # the bulk selection limit: no context holds more rows
FAILED = "This confirmation could not be prepared."
_INTERACTIVE_BLOCKS = frozenset({"Form", "ActionForm", "ActionButton"})

type Problem = tuple[int, str]


def _check_preview_value(value: object) -> None:
    if type(value).__name__ in _INTERACTIVE_BLOCKS:
        raise TypeError(
            f"Confirmation.blocks cannot contain interactive {type(value).__name__}"
        )


def _check_preview_item(item: object) -> None:
    if not isinstance(item, Block):
        raise TypeError(
            f"Confirmation.blocks entries must be Block, not {type(item).__name__}"
        )
    _check_preview_value(item)
    if isinstance(item, Section):
        _check_preview_blocks(tuple(item.blocks))
    elif isinstance(item, Table):
        for cell in (c for row in item.rows for c in row):
            _check_preview_value(cell)
    elif isinstance(item, Details):
        for val in item.fields.values():
            _check_preview_value(val)


def _check_preview_blocks(blocks: tuple[Block, ...]) -> None:
    if not isinstance(blocks, tuple):
        raise TypeError("Confirmation.blocks must be a tuple of Block instances")
    if len(blocks) > MAX_BLOCKS:
        raise ValueError(f"Confirmation.blocks cannot exceed {MAX_BLOCKS} blocks")
    for item in blocks:
        _check_preview_item(item)


@dataclasses.dataclass(frozen=True, slots=True)
class Confirmation:
    """The title, text, and optional read-only preview blocks of a confirmation page.
    All plain text is escaped by the admin."""

    title: str
    body: str
    blocks: tuple[Block, ...] = ()
    submit: str = ""
    tone: Tone | str = ""
    can_confirm: bool = True

    def __post_init__(self) -> None:
        for name, value, limit in (
            ("title", self.title, MAX_TITLE),
            ("body", self.body, MAX_BODY),
        ):
            if (
                not isinstance(value, str)
                or not value.strip()
                or "\x00" in value
                or len(value) > limit
            ):
                raise ValueError(
                    f"Confirmation.{name} must be 1 to {limit} characters of text"
                )
        _check_preview_blocks(self.blocks)
        if self.submit != "" and (
            not isinstance(self.submit, str)
            or not self.submit.strip()
            or "\x00" in self.submit
            or len(self.submit) > MAX_SUBMIT
        ):
            raise ValueError(
                f"Confirmation.submit must be 1 to {MAX_SUBMIT} characters of text"
            )
        if self.tone != "":
            Tone(self.tone)
        if not isinstance(self.can_confirm, bool):
            raise TypeError("Confirmation.can_confirm must be a bool")


@dataclasses.dataclass(frozen=True, slots=True)
class ConfirmContext[M: Model]:
    """What a confirmation is about. ``rows`` are the selected rows (bulk) or the
    row to delete, already limited to the caller's scope and permissions, at most
    ``CONFIRM_ROWS``; ``keys`` are their primary keys as text. An ``@site.action``
    has no rows: its typed path parameters are in ``params``, validated form data
    in ``data``, uploaded files in ``files``, and ``row`` / ``scoped_rows`` read
    through the registered model admins."""

    principal: Caller[Any]
    action: str
    rows: tuple[M, ...] = ()
    keys: tuple[str, ...] = ()
    params: Mapping[str, object] = dataclasses.field(default_factory=dict)
    data: Any = None
    files: Mapping[str, UploadedFile | None] = dataclasses.field(default_factory=dict)
    _site: Site | None = dataclasses.field(default=None, repr=False, compare=False)

    @property
    def count(self) -> int:
        return len(self.rows)

    async def row[R: Model](
        self,
        model: type[R],
        key: object,
        action: str = "view",
        *,
        slug: str | None = None,
    ) -> R:
        """The row of ``model`` with primary key ``key`` if the caller may
        ``action`` it, otherwise ``NotFound``; see ``ActionRequest.row``."""
        if self._site is None:
            raise NotFound("Not found.")
        return await self._site.scoped_row(model, key, action, slug)

    async def scoped_rows[R: Model](
        self,
        model: type[R],
        narrow: Callable[[QuerySet[R]], QuerySet[R]] | None = None,
        *,
        action: str = "view",
        slug: str | None = None,
    ) -> list[R]:
        """The rows of ``model`` the caller may ``view`` (and ``action``)."""
        if self._site is None:
            raise NotFound("Not found.")
        return await self._site.scoped_rows(model, narrow, action, slug)


type ConfirmFactory[M: Model] = Callable[
    [ConfirmContext[M]], Confirmation | Awaitable[Confirmation]
]
type ConfirmText[M: Model] = str | ConfirmFactory[M]


class _Failed(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem[1])
        self.problem = problem


class _RollbackPreview(Exception):
    def __init__(self, result: object) -> None:
        super().__init__("rollback preview savepoint")
        self.result = result


async def _run(
    factory: Callable[[ConfirmContext[Any]], object],
    context: ConfirmContext[Any],
    *,
    allow_form_error: bool = False,
) -> object:
    from hinoki.admin.actions import FormError  # noqa: PLC0415 - avoid cycle

    database = database_var.get()
    try:
        async with database.atomic() if database is not None else _nothing():
            result = factory(context)
            if inspect.isawaitable(result):
                result = await result
            if database is not None:
                raise _RollbackPreview(result)
    except _RollbackPreview as rolled:
        return rolled.result
    except FormError:
        if allow_form_error:
            raise
        log.exception("admin: building the confirmation for %s failed", context.action)
        raise _Failed((409, FAILED)) from None
    except NotFound:
        raise _Failed((404, "Not found.")) from None
    except Refusal as error:
        raise _Failed((409, str(error) or FAILED)) from None
    except Exception:
        log.exception("admin: building the confirmation for %s failed", context.action)
        raise _Failed((409, FAILED)) from None
    return result


async def resolve(
    factory: Callable[[ConfirmContext[Any]], object],
    context: ConfirmContext[Any],
    *,
    optional: bool = False,
    allow_form_error: bool = False,
) -> Confirmation | Problem | None:
    """The ``Confirmation`` ``factory`` builds for ``context`` (``None`` too when
    ``optional``), or the refusal to show instead. Any failure is logged and
    answered with a generic message; a ``Refusal`` shows its own, ``NotFound``
    is a 404. A savepoint keeps a failed query from aborting the request's
    transaction."""
    try:
        result = await _run(factory, context, allow_form_error=allow_form_error)
    except _Failed as failed:
        return failed.problem
    if isinstance(result, Confirmation) or (optional and result is None):
        return result
    log.error(
        "admin: the confirmation for %s returned %s, not a Confirmation",
        context.action,
        type(result).__name__,
    )
    return (409, FAILED)


def _nothing() -> contextlib.nullcontext[None]:
    return contextlib.nullcontext()
