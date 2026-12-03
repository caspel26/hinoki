"""Threads for plain ``def`` model hooks, so they run off the event loop and
may use the blocking model, cache and client calls.

They are not the handler pool: a sync handler holds one of its threads while its
``save()`` runs on the loop, so a hook queued behind it could never start. For
the same reason a hook that writes another hooked model uses the pool of the next
depth, never the one its own thread belongs to."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from contextvars import ContextVar

from hinoki.errors import ModelError
from hinoki.runtime.executor import SyncExecutor

HOOK_QUEUE = 1024
MAX_HOOK_DEPTH = 8

hook_depth: ContextVar[int] = ContextVar("hinoki_hook_depth", default=0)


def _close(pools: dict[int, SyncExecutor]) -> None:
    while pools:
        pools.popitem()[1].close()


class HookThreads:
    """The hook pools of one ``Database``, one per depth, opened on first use.

    ``workers`` is the connection limit: every write running a hook holds a
    connection, so none waits for a thread while the writes that have one wait
    for a row it locked."""

    def __init__(self, workers: int) -> None:
        self.workers = workers
        self.pools: dict[int, SyncExecutor] = {}
        # Idle threads must not outlive a database that was never closed.
        weakref.finalize(self, _close, self.pools)

    async def run[R](self, hook: Callable[[], R]) -> R:
        depth = hook_depth.get()
        if depth >= MAX_HOOK_DEPTH:
            raise ModelError(
                f"model hooks nested deeper than {MAX_HOOK_DEPTH}: a sync hook "
                "keeps writing models that run another sync hook"
            )
        pool = self.pools.get(depth)
        if pool is None:
            pool = self.pools[depth] = SyncExecutor(self.workers, HOOK_QUEUE)
            pool.start()
        token = hook_depth.set(depth + 1)
        try:
            return await pool.run(hook)
        finally:
            hook_depth.reset(token)

    def close(self) -> None:
        _close(self.pools)
