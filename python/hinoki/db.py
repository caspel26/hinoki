"""Database access: pooled, typed, with transactions bound to the task context.

``Database`` wraps the native engine. Create it inside a worker (a module
lifespan), never at import. Inside ``async with database.atomic():`` every
``afetch``/``aexecute`` of that task uses the transaction's connection; nested
scopes become savepoints; leaving the scope commits, or rolls back on any
exception (including cancellation and timeouts).

``db.atomic`` opens the same scope on the current database (the one a request
or ``use_database`` made active): ``async with db.atomic():`` for a block, or
``@db.atomic`` / ``@db.atomic()`` on an ``async def`` for a whole call.

The namespace also carries the model declaration decorators, so a models
module reads ``from hinoki import db`` and then ``@db.table("posts")``,
``@db.unique("author_id", "slug")``, ``@db.indexed("created_at")``,
``@db.ordered_by("-created_at")``, ``@db.check("low", "<=", "high",
name="ck_range")`` and ``@db.timestamps()``. They are the
decorators of ``hinoki.orm.options`` (the same objects), loaded on first
access.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import ipaddress
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, Token
from types import TracebackType
from typing import TYPE_CHECKING, Any, Literal, overload
from urllib.parse import parse_qsl, urlsplit

from hinoki import core, journal
from hinoki.blocking import run_sync
from hinoki.context import borrower, lends_transaction, span_recorder, trace_context
from hinoki.core import (
    CheckViolation,
    DatabaseError,
    Deadlock,
    ForeignKeyViolation,
    LockNotAvailable,
    NotNullViolation,
    UniqueViolation,
)
from hinoki.errors import APIError
from hinoki.keyring import KeyRing
from hinoki.modules import Module, ModuleContext, Resource
from hinoki.routing import NoTransaction
from hinoki.runtime.endings import isolated_error
from hinoki.runtime.hookthreads import HookThreads, framework_depth

if TYPE_CHECKING:
    from hinoki.core import (
        Param,
        Row,
        _CursorCodec,
        _ModelRows,
        _ProjectedRows,
        _RowPlan,
    )
    from hinoki.orm.options import (
        check,
        indexed,
        ordered_by,
        soft_delete,
        table,
        timestamps,
        track_status,
        unique,
    )

__all__ = [
    "Atomic",
    "AtomicScope",
    "CheckViolation",
    "Database",
    "DatabaseError",
    "DatabaseModule",
    "Deadlock",
    "ForeignKeyViolation",
    "LockNotAvailable",
    "NoTransaction",
    "NotNullViolation",
    "UniqueViolation",
    "atomic",
    "check",
    "indexed",
    "ordered_by",
    "soft_delete",
    "table",
    "timestamps",
    "track_status",
    "unique",
]

log = logging.getLogger("hinoki.db")


# The model decorators are those of hinoki.orm.options, re-exported lazily:
# hinoki.orm imports this module (hinoki.orm.context), so a module-level import
# here would be circular, and importing hinoki.db should not load the ORM.
MODEL_DECORATORS = frozenset(
    {
        "check",
        "indexed",
        "ordered_by",
        "soft_delete",
        "table",
        "timestamps",
        "track_status",
        "unique",
    }
)

if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        if name in MODEL_DECORATORS:
            from hinoki.orm import options  # noqa: PLC0415 - circular, see above

            found: object = getattr(options, name)
            globals()[name] = found  # later lookups skip this function
            return found
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


NATIVE_OWNER = object()


def current_owner() -> object:
    """Who owns a transaction opened now: the running task, or, in a coroutine
    Rust drives (which has no task), one marker; each request runs in its own
    context, so the transaction variable never crosses requests."""
    if core.driving():
        return NATIVE_OWNER
    return asyncio.current_task()


CommitCallback = Callable[[], object]
CommitErrorHandler = Callable[[BaseException], object]


class ActiveTransaction:
    """A native transaction, the task that owns it and its savepoint counter."""

    def __init__(self, database: Database, native_tx: core.Transaction) -> None:
        self.database = database
        self.native = native_tx
        self.owner = current_owner()
        self.savepoints = 0
        self.finished = False
        self.rollback_only = False
        # Set on the retry of a deadlocked write: MySQL and MariaDB then lock
        # for writing even the rows they only check.
        self.lock_exclusively = False
        # Set while the pipeline would run the write again if it were given up.
        self.reruns = False
        self.commit_callbacks: list[
            tuple[CommitCallback, CommitErrorHandler | None]
        ] = []

    def next_savepoint(self) -> str:
        """A name never reused within this transaction, so sibling scopes can
        not release or roll back each other's savepoints."""
        self.savepoints += 1
        return f"hinoki_sp_{self.savepoints}"


current: ContextVar[ActiveTransaction | None] = ContextVar(
    "hinoki_transaction", default=None
)

# Set while the ORM reads rows it will build models from (``stored_rows``).
reading_stored: ContextVar[bool] = ContextVar("hinoki_stored_rows", default=False)


async def stored_rows(database: Database, sql: str, params: list[Any]) -> list[Row]:
    """The rows of ``sql`` as ``Model.from_row`` reads them: a JSON string the
    driver decoded is marked as one. The read goes through ``database.afetch``."""
    token = reading_stored.set(True)
    try:
        return await database.afetch(sql, *params)
    finally:
        reading_stored.reset(token)


def may_nest(active: ActiveTransaction) -> bool:
    """Whether the running task may open a savepoint in ``active``: it owns the
    transaction, or a ``def`` model hook lent it to this task."""
    owner = current_owner()
    return owner is active.owner or (owner is not None and owner is borrower.get())


@contextmanager
def lending_transaction() -> Iterator[None]:
    """For a thread about to block in ``run_sync``: the task it hands over may
    open savepoints in the transaction the thread is working in, unless the
    thread runs a ``def`` model hook of a task that may not nest in it."""
    token = lends_transaction.set(lends_transaction.get() is not False)
    try:
        yield
    finally:
        lends_transaction.reset(token)


@contextmanager
def lent_transaction(database: Database) -> Iterator[None]:
    """Wrap the wait for a ``def`` model hook, whose calls arrive as tasks."""
    active = database.active()
    token = lends_transaction.set(None if active is None else may_nest(active))
    try:
        yield
    finally:
        lends_transaction.reset(token)


def warn_unverified_tls(url: str) -> None:
    """Warn when a PostgreSQL URL to a remote host leaves ``sslmode`` at its
    default (``prefer``): a network attacker can strip TLS or impersonate the
    server. The URL is not logged, it holds the password."""
    if not url.startswith(("postgres://", "postgresql://")):
        return
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return
    if any(key == "sslmode" for key, _ in parse_qsl(parts.query)):
        return
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host in {"", "localhost"} or host.lower().startswith(("/", "%2f"))
    if not local:
        log.warning(
            "database host %r is remote and sslmode is not set (it defaults to "
            "prefer, which a network attacker can downgrade); use "
            "sslmode=verify-full",
            host,
        )


class Database(Resource):
    """A connection pool for one configured database backend."""

    _hook_threads: HookThreads | None = None
    _framework_threads: HookThreads | None = None

    def __init__(
        self,
        engine: core.Database,
        max_size: int = 10,
        keyring: KeyRing | None = None,
        hash_keyring: KeyRing | None = None,
    ) -> None:
        self.engine = engine
        # Seals and opens the ``field(encrypted=True)`` columns.
        self.keyring = keyring
        # Hashes the ``field(hash_of=...)`` columns.
        self.hash_keyring = hash_keyring
        self.max_size = max_size

    @property
    def hook_threads(self) -> HookThreads:
        """Where plain ``def`` model hooks of writes on this database run."""
        if self._hook_threads is None:
            self._hook_threads = HookThreads(self.max_size)
        return self._hook_threads

    @property
    def framework_threads(self) -> HookThreads:
        """Where plain ``def`` framework hooks called inside a transaction run."""
        if self._framework_threads is None:
            self._framework_threads = HookThreads(self.max_size, framework_depth)
        return self._framework_threads

    async def drain_hooks(self, timeout: float) -> None:
        """Wait, bounded, for the hooks still running on either set of threads."""
        pools = (self._hook_threads, self._framework_threads)
        await asyncio.gather(*(p.drain(timeout) for p in pools if p is not None))

    @classmethod
    async def connect(
        cls,
        url: str,
        *,
        max_size: int = 10,
        wait: float = 5.0,
        keyring: KeyRing | None = None,
        hash_keyring: KeyRing | None = None,
    ) -> Database:
        """Open the pool and check the server; PostgreSQL URLs may configure TLS."""
        warn_unverified_tls(url)
        engine = await core.Database.connect(url, max_size, int(wait * 1000))
        return cls(engine, max_size, keyring, hash_keyring)

    def active(self) -> ActiveTransaction | None:
        found = current.get()
        if found is None or found.database is not self:
            return None
        if found.finished:
            raise DatabaseError(
                "the transaction has ended; a task that outlives its "
                "atomic scope cannot use the database"
            )
        return found

    @property
    def dialect(self) -> str:
        """The selected dialect: ``postgres``, ``sqlite``, ``mysql`` or ``mariadb``."""
        return self.engine.dialect

    async def afetch(self, sql: str, *params: Param) -> list[Row]:
        """Rows as dicts, with placeholders selected by the active backend."""
        active = self.active()
        target = active.native if active else self.engine
        read = target.fetch_stored if reading_stored.get() else target.fetch
        return await _traced_db(
            self.dialect, sql, lambda: read(sql, list(params)), len(params)
        )

    async def fetch_models(
        self, sql: str, params: list[Any], plan: _ModelRows
    ) -> list[Any]:
        """Rows built into finished model instances (private; ``QuerySet.fetch``)."""
        active = self.active()
        target = active.native if active else self.engine
        return await _traced_db(
            self.dialect,
            sql,
            lambda: target.fetch_models(sql, list(params), plan),
            len(params),
        )

    async def fetch_page_models(
        self,
        rows_sql: str,
        rows_params: list[Any],
        count_sql: str,
        count_params: list[Any],
        plan: _ModelRows,
        *,
        concurrent: bool = False,
    ) -> tuple[list[Any], int]:
        """Fetch one page of model instances and its total count (private)."""
        active = self.active()
        target = active.native if active else self.engine
        return await _traced_db(
            self.dialect,
            rows_sql,
            lambda: target.fetch_page_models(
                rows_sql,
                list(rows_params),
                count_sql,
                list(count_params),
                plan,
                concurrent,
            ),
            len(rows_params),
        )

    async def fetch_page_rows(
        self,
        rows_sql: str,
        rows_params: list[Any],
        count_sql: str,
        count_params: list[Any],
        *,
        concurrent: bool = False,
    ) -> tuple[list[Row], int]:
        """Fetch one page of raw rows and its total count (private)."""
        active = self.active()
        target = active.native if active else self.engine
        return await _traced_db(
            self.dialect,
            rows_sql,
            lambda: target.fetch_page_rows(
                rows_sql,
                list(rows_params),
                count_sql,
                list(count_params),
                concurrent,
            ),
            len(rows_params),
        )

    def fetch_projected_list(
        self,
        sql: str,
        params: list[Any],
        plan: _RowPlan,
    ) -> Awaitable[_ProjectedRows | list[Row]]:
        """Fetch rows pre-encoded to JSON by Rust, or raw rows on fallback."""
        active = self.active()
        target = active.native if active else self.engine
        journal.note_sql(sql, len(params))
        return target.fetch_projected_list(
            sql, params if type(params) is list else list(params), plan
        )

    def fetch_projected_one(
        self,
        sql: str,
        params: list[Any],
        plan: _RowPlan,
        owner: Any = None,
    ) -> Awaitable[_ProjectedRows | list[Row] | str | None]:
        """Fetch one row pre-encoded to JSON by Rust, ``None`` if empty,
        ``"multiple"`` if >1 row, or raw rows on fallback. ``owner`` is the
        primary key the query names, if any, so the engine can read the
        prefetches in the same round trip."""
        active = self.active()
        target = active.native if active else self.engine
        journal.note_sql(sql, len(params))
        return target.fetch_projected_one(
            sql, params if type(params) is list else list(params), plan, owner
        )

    def fetch_projected_page(
        self,
        rows_sql: str,
        rows_params: list[Any],
        count_sql: str,
        count_params: list[Any],
        plan: _RowPlan,
        page_window: tuple[int, int],
        *,
        concurrent: bool = False,
    ) -> Awaitable[_ProjectedRows | tuple[list[Row], int]]:
        """Fetch one page pre-encoded to JSON by Rust, or raw rows on fallback."""
        page, page_size = page_window
        active = self.active()
        target = active.native if active else self.engine
        journal.note_sql(rows_sql, len(rows_params))
        return target.fetch_projected_page(
            rows_sql,
            rows_params if type(rows_params) is list else list(rows_params),
            count_sql,
            count_params if type(count_params) is list else list(count_params),
            plan,
            page,
            page_size,
            concurrent,
        )

    async def _fetch_page_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        page: int,
        page_size: int,
        total: int,
    ) -> bytes | list[Row]:
        """Private generated-list fetch; fallback rows are already fetched."""
        active = self.active()
        target = active.native if active else self.engine
        journal.note_sql(sql, len(params))
        return await target._fetch_page_wire(
            sql, params, plan, (page, page_size, total)
        )

    async def _fetch_cursor_wire(
        self,
        sql: str,
        params: list[Param],
        plan: _RowPlan,
        codec: _CursorCodec,
        keys: list[str],
        limit: int,
        mode: int,
    ) -> bytes | tuple[list[Row], bool]:
        """Private keyset-list fetch: the page JSON, or the rows (in page order,
        cut to ``limit``) and whether more exist when Rust cannot encode them."""
        active = self.active()
        target = active.native if active else self.engine
        journal.note_sql(sql, len(params))
        return await target._fetch_cursor_wire(
            sql, params, plan, codec, keys, limit, mode
        )

    async def afetch_one(self, sql: str, *params: Param) -> Row | None:
        rows = await self.afetch(sql, *params)
        return rows[0] if rows else None

    async def aexecute(self, sql: str, *params: Param) -> int:
        """Number of affected rows; raw SQL placeholders follow the backend."""
        active = self.active()
        target = active.native if active else self.engine
        return await _traced_db(
            self.dialect, sql, lambda: target.execute(sql, list(params)), len(params)
        )

    def atomic(
        self, *, commit_on_error: bool = False, shared: bool = False
    ) -> AtomicScope:
        """``async with database.atomic():`` — commit on success, roll back on
        any exception; inside an open scope of the same task, a savepoint."""
        return AtomicScope(self, commit_on_error=commit_on_error, shared=shared)

    def after_commit(
        self,
        callback: Callable[[], object],
        *,
        on_error: Callable[[BaseException], object] | None = None,
    ) -> None:
        """Run ``callback`` (sync or async) after the outermost transaction
        commits, in registration order. A rollback, of the transaction or of
        the savepoint scope it was registered in, drops it; an exception in a
        callback is logged and does not undo the commit.

        When ``on_error`` (sync or async) is given, it is called with the
        exception after the failure is logged; if ``on_error`` itself raises,
        that failure is logged too and the remaining callbacks still run."""
        active = self.active()
        if active is None:
            raise DatabaseError("after_commit needs an active transaction")
        active.commit_callbacks.append((callback, on_error))

    def migration(self) -> AtomicScope:
        """An exclusive migration transaction with backend locking semantics."""
        return AtomicScope(self, migration=True)

    def close(self) -> None:
        for threads in (self._hook_threads, self._framework_threads):
            if threads is not None:
                threads.close()
        self.engine.close()

    def status(self) -> tuple[int, int]:
        """``(connections, idle)`` in the pool."""
        return self.engine.status()


def commits_on_error(exc: BaseException) -> bool:
    """Whether the outermost scope an exception leaves commits instead of
    rolling back: only an ``APIError`` that asked for it with ``commit=True``."""
    return isinstance(exc, APIError) and exc.commit is True


class AtomicScope:
    """``async with database.atomic():`` — commit, rollback or savepoint."""

    def __init__(
        self,
        database: Database,
        *,
        migration: bool = False,
        commit_on_error: bool = False,
        shared: bool = False,
    ) -> None:
        self.database = database
        self.migration = migration
        self.commit_on_error = commit_on_error
        self.shared = shared
        self.state: ActiveTransaction | None = None
        self.token: Token[ActiveTransaction | None] | None = None
        self.savepoint: str | None = None
        self.callback_mark = 0

    async def __aenter__(self) -> AtomicScope:
        await self.open(shared=self.shared)
        if self.savepoint is None:
            self.token = current.set(self.state)
        return self

    def __enter__(self) -> AtomicScope:
        """The same scope for a sync handler on a worker thread. The calls run
        on the worker's loop through ``run_sync``, whose tasks get a copy of the
        thread's context, so the transaction is made current here, on the thread.
        The thread blocks on every call, so a nested scope may not be opened by
        another task: it is a savepoint of the open transaction."""
        run_sync(self.open(shared=True))
        if self.savepoint is None:
            self.token = current.set(self.state)
        return self

    async def open(self, *, shared: bool) -> None:
        """Begin the transaction, or a savepoint inside the open one. ``shared``
        lets a scope opened by a different task of a sync handler's thread nest."""
        parent = self.database.active()
        if parent is None:
            native_tx = (
                await self.database.engine.begin_migration()
                if self.migration
                else await self.database.engine.begin()
            )
            self.state = ActiveTransaction(self.database, native_tx)
            journal.note_tx("begin")
            return
        if not shared and current_owner() is not parent.owner:
            raise DatabaseError(
                "nested atomic scopes (savepoints) must be opened by the "
                "task that owns the transaction"
            )
        if self.migration:
            raise DatabaseError("migration transactions cannot be nested")
        self.state = parent
        self.savepoint = parent.next_savepoint()
        journal.note_tx("savepoint")
        self.callback_mark = len(parent.commit_callbacks)
        await parent.native.execute(f"SAVEPOINT {self.savepoint}", [])

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self.token is not None:
            current.reset(self.token)
        await self.close(exc)

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self.token is not None:
            current.reset(self.token)
        run_sync(self.close(exc))

    async def close(self, exc: BaseException | None) -> None:
        state = self.state
        if state is None:
            raise RuntimeError("atomic scope was not entered")
        if self.savepoint is not None:
            journal.note_tx("release" if exc is None else "rollback_to")
            await self.leave_savepoint(state, exc)
            return
        state.finished = True
        if exc is not None and not (self.commit_on_error and commits_on_error(exc)):
            journal.note_tx("rollback", type(exc).__name__)
            await self.rollback(state)
            return
        if state.rollback_only:
            journal.note_tx("rollback", "savepoint")
            await self.rollback(state)
            raise DatabaseError("cannot commit after a failed savepoint rollback")
        try:
            await state.native.commit()  # a failed commit is an error, not success
            journal.note_tx("commit")
        except core.DatabaseError:
            # PyTransaction::finish already consumed and abandoned the transaction
            # before the driver returned this error (e.g. deferred FK at COMMIT).
            raise
        except BaseException:
            await self.rollback(state)  # make sure nothing stays open
            raise
        await self.run_commit_callbacks(state)

    async def leave_savepoint(
        self, state: ActiveTransaction, exc: BaseException | None
    ) -> None:
        """A failed release also drops the block's after_commit callbacks."""
        if exc is not None:
            await self.undo_savepoint(state, exc)
            return
        try:
            await state.native.execute(f"RELEASE SAVEPOINT {self.savepoint}", [])
        except BaseException as failure:
            await self.undo_savepoint(state, failure)
            raise

    async def undo_savepoint(
        self, state: ActiveTransaction, original: BaseException
    ) -> None:
        """Keep the original error, including cancellation, if cleanup fails.
        ROLLBACK TO keeps the savepoint open, so release it afterwards.
        """
        del state.commit_callbacks[self.callback_mark :]
        try:
            await state.native.execute(f"ROLLBACK TO SAVEPOINT {self.savepoint}", [])
            await state.native.execute(f"RELEASE SAVEPOINT {self.savepoint}", [])
        except BaseException as failure:
            state.rollback_only = True
            if not isinstance(failure, Exception):
                raise
            if isinstance(original, Deadlock):  # the transaction is already gone
                log.debug("savepoint %s went with the deadlock", self.savepoint)
            elif not isinstance(original, asyncio.CancelledError):
                log.exception("rolling back savepoint %s failed", self.savepoint)

    @staticmethod
    async def _handle_commit_error(
        exc: BaseException, on_error: CommitErrorHandler | None
    ) -> None:
        log.exception("an after_commit callback failed")
        if on_error is None:
            return
        try:
            handled = on_error(exc)
            if inspect.isawaitable(handled):
                await handled
        except BaseException as failure:
            isolated_error(failure)  # raises a cancellation that was asked for
            log.exception("an after_commit on_error handler failed")

    @staticmethod
    async def run_commit_callbacks(state: ActiveTransaction) -> None:
        for callback, on_error in state.commit_callbacks:
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except BaseException as exc:
                error = isolated_error(exc)  # raises a requested cancellation
                await AtomicScope._handle_commit_error(error, on_error)

    @staticmethod
    async def rollback(state: ActiveTransaction) -> None:
        """Roll back; if that fails the native side discards the connection."""
        try:
            await state.native.rollback()
        except Exception:
            log.exception("rollback failed; the connection will be discarded")


# The scopes ``db.atomic()`` blocks have open in this task or thread, innermost
# last. Blocks exit in reverse order of entry, so one module-level stack serves
# every Atomic object, including one reused by concurrent tasks.
open_scopes: ContextVar[tuple[AtomicScope, ...]] = ContextVar(
    "hinoki_atomic_scopes", default=()
)


class Atomic:
    """``db.atomic()``: an atomic scope on the current database, as a block or
    as a decorator.

    ``async with db.atomic():`` opens ``current_database().atomic()`` when the
    block is entered; ``with db.atomic():`` does the same in a sync handler.
    Decorating an ``async def`` or a plain ``def`` opens a fresh scope for every
    call: returning commits, an exception rolls back, and a call made inside an
    already atomic scope becomes a savepoint.
    """

    async def __aenter__(self) -> AtomicScope:
        scope = current_scope()
        await scope.__aenter__()
        open_scopes.set((*open_scopes.get(), scope))
        return scope

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.leave().__aexit__(exc_type, exc, tb)

    def __enter__(self) -> AtomicScope:
        scope = current_scope().__enter__()
        open_scopes.set((*open_scopes.get(), scope))
        return scope

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.leave().__exit__(exc_type, exc, tb)

    def leave(self) -> AtomicScope:
        """Pop this task's innermost open scope."""
        stack = open_scopes.get()
        if not stack:
            raise RuntimeError("atomic scope was not entered")
        open_scopes.set(stack[:-1])
        return stack[-1]

    @overload
    def __call__[**P, R](
        self, func: Callable[P, Coroutine[Any, Any, R]]
    ) -> Callable[P, Coroutine[Any, Any, R]]: ...
    @overload
    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]: ...
    def __call__(self, func: Callable[..., Any]) -> Callable[..., Any]:
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def atomic_call(*args: Any, **kwargs: Any) -> Any:
                async with current_scope():
                    return await func(*args, **kwargs)

            return atomic_call

        @functools.wraps(func)
        def sync_call(*args: Any, **kwargs: Any) -> Any:
            with current_scope():
                return func(*args, **kwargs)

        return sync_call


def locking_exclusively() -> bool:
    """Whether checks in the open transaction lock for writing."""
    transaction = current.get()
    return transaction is not None and transaction.lock_exclusively


def may_run_again() -> bool:
    """Whether the open transaction's write is run again if it raises
    ``Deadlock``."""
    transaction = current.get()
    return transaction is not None and transaction.reruns


class StaleRow(Deadlock):
    """A row changed while a generated write waited for it: the write is run
    again. Raised only where ``may_run_again``, so no request ever sees it."""


def current_scope() -> AtomicScope:
    """A new atomic scope on the database that is current for this task."""
    # hinoki.orm.context imports this module; importing it at the top would be
    # circular, and using hinoki.db must not load the ORM.
    from hinoki.orm.context import current_database  # noqa: PLC0415

    return current_database().atomic(commit_on_error=True)


@overload
def atomic[**P, R](
    func: Callable[P, Coroutine[Any, Any, R]], /
) -> Callable[P, Coroutine[Any, Any, R]]: ...
@overload
def atomic[**P, R](func: Callable[P, R], /) -> Callable[P, R]: ...
@overload
def atomic() -> Atomic: ...
def atomic(func: Callable[..., Any] | None = None, /) -> Any:
    """``async with db.atomic():``, ``with db.atomic():``, ``@db.atomic`` or
    ``@db.atomic()``: run a block or a function, ``async def`` or plain ``def``,
    atomically on the current database. The sync forms are for sync handlers."""
    if func is None:
        return Atomic()
    return Atomic()(func)


class DatabaseModule(Module):
    """Opens a ``Database`` for the worker and provides it to other modules.

    ``app.install(DatabaseModule(url))``; actions with ``atomic=True``
    and other modules obtain it with ``ctx.get(Database)``. The pool is
    created in the worker's lifespan and closed when it ends.
    """

    name = "database"

    def __init__(
        self,
        url: str,
        *,
        max_size: int = 10,
        wait: float = 5.0,
        keyring: KeyRing | None = None,
        hash_keyring: KeyRing | None = None,
    ) -> None:
        self.keyring = keyring
        self.hash_keyring = hash_keyring
        self.url = url
        self.max_size = max_size
        self.wait = wait

    @classmethod
    def from_settings(cls, settings: object) -> DatabaseModule:
        """The module for ``settings.database`` (a ``DatabaseSettings``: url and
        max_size), so ``Hinoki(settings=..., modules=[DatabaseModule])`` works."""
        group = getattr(settings, "database", None)
        if group is None or not hasattr(group, "url"):
            raise TypeError(
                "DatabaseModule needs a `database: DatabaseSettings` field in the "
                "application's settings"
            )
        keys, hash_keys = group.encryption_keys, group.hash_keys
        return cls(
            group.url.reveal(),
            max_size=group.max_size,
            keyring=None if keys is None else KeyRing.parse(keys),
            hash_keyring=None if hash_keys is None else KeyRing.parse(hash_keys),
        )

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        database = await Database.connect(
            self.url,
            max_size=self.max_size,
            wait=self.wait,
            keyring=self.keyring,
            hash_keyring=self.hash_keyring,
        )
        ctx.provide(Database, database)
        try:
            yield
        except BaseException:
            # Keep the exception from the application: a close failure on top
            # of it is logged, not allowed to replace it.
            try:
                database.close()
            except DatabaseError:
                log.exception("database close failed while another error was raised")
            raise
        database.close()


_SAFE_DB_OPS = frozenset(
    {"SELECT", "INSERT", "UPDATE", "DELETE", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT"}
)


def numbered_placeholders(dialect: str, sql: str) -> str:
    """``sql`` written with ``?``, in the placeholder style of ``dialect``:
    PostgreSQL numbers them. Only for fixed statements with no ``?`` in a string."""
    if dialect != "postgres":
        return sql
    first, *rest = sql.split("?")
    return first + "".join(f"${n}{part}" for n, part in enumerate(rest, 1))


def _sql_operation(sql: str) -> str:
    head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else "SQL"
    return head if head in _SAFE_DB_OPS else "SQL"


async def _traced_db[T](
    dialect: str, sql: str, call: Callable[[], Awaitable[T]], params: int = 0
) -> T:
    journal.note_sql(sql, params)
    recorder = span_recorder.get()
    if recorder is None:
        return await call()
    from hinoki.tracing import Span, TraceContext  # noqa: PLC0415 - avoid cycle

    parent = trace_context.get()
    child = parent.child_span() if parent is not None else TraceContext.from_headers()
    op = _sql_operation(sql)
    start_ns = time.monotonic_ns()
    status: Literal["ok", "error"] = "ok"
    try:
        return await call()
    except BaseException:
        status = "error"
        raise
    finally:
        recorder(
            Span(
                trace_id=child.trace_id,
                span_id=child.span_id,
                parent_span_id=child.parent_span_id,
                name=f"DB {op}",
                kind="db",
                start_ns=start_ns,
                end_ns=time.monotonic_ns(),
                status=status,
                attributes={"db.system": dialect, "db.operation": op},
            )
        )
