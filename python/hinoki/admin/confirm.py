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

from hinoki.admin.parts import Refusal
from hinoki.auth import Caller
from hinoki.errors import NotFound
from hinoki.orm import Model
from hinoki.orm.context import database_var

if TYPE_CHECKING:
    from hinoki.admin.site import Site

log = logging.getLogger("hinoki.admin")

MAX_TITLE = 200
MAX_BODY = 2000
CONFIRM_ROWS = 200  # the bulk selection limit: no context holds more rows
FAILED = "This confirmation could not be prepared."

type Problem = tuple[int, str]


@dataclasses.dataclass(frozen=True, slots=True)
class Confirmation:
    """The title and the text of a confirmation page, as plain text: the admin
    escapes both."""

    title: str
    body: str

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


@dataclasses.dataclass(frozen=True, slots=True)
class ConfirmContext[M: Model]:
    """What a confirmation is about. ``rows`` are the selected rows (bulk) or the
    row to delete, already limited to the caller's scope and permissions, at most
    ``CONFIRM_ROWS``; ``keys`` are their primary keys as text. An ``@site.action``
    has no rows: its typed path parameters are in ``params`` and ``row`` reads a
    row the way the action's own ``row`` does."""

    principal: Caller[Any]
    action: str
    rows: tuple[M, ...] = ()
    keys: tuple[str, ...] = ()
    params: Mapping[str, object] = dataclasses.field(default_factory=dict)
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


type ConfirmFactory[M: Model] = Callable[
    [ConfirmContext[M]], Confirmation | Awaitable[Confirmation]
]
type ConfirmText[M: Model] = str | ConfirmFactory[M]


class _Failed(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem[1])
        self.problem = problem


async def _run(
    factory: Callable[[ConfirmContext[Any]], object], context: ConfirmContext[Any]
) -> object:
    database = database_var.get()
    try:
        async with database.atomic() if database is not None else _nothing():
            result = factory(context)
            if inspect.isawaitable(result):
                result = await result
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
) -> Confirmation | Problem | None:
    """The ``Confirmation`` ``factory`` builds for ``context`` (``None`` too when
    ``optional``), or the refusal to show instead. Any failure is logged and
    answered with a generic message; a ``Refusal`` shows its own, ``NotFound``
    is a 404. A savepoint keeps a failed query from aborting the request's
    transaction."""
    try:
        result = await _run(factory, context)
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
