"""A worker-owned Redis connection pool: ``RedisModule`` and the ``Redis`` resource.

    app = Hinoki(modules=[RedisModule("rediss://user:secret@redis.internal:6380/0")])

Declaring the module opens nothing. Each worker's lifespan builds its own bounded
pool (the Rust RESP2 client ``RedisCache`` uses), connections open lazily on the
event loop that first uses it, and shutdown closes it. A handler, a session store
(``hinoki.sessions.RedisSessionStore``) or a rate limit
(``hinoki.ratelimit.RedisRateLimit``) reaches it as the ``Redis`` resource.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from typing import TypeVar

from hinoki.cache import DEFAULT_MAX_VALUE_BYTES, RedisCache
from hinoki.fields import Secret
from hinoki.modules import Module, ModuleContext, Resource

T = TypeVar("T")
MAX_PREFIX = 128

__all__ = ["Redis", "RedisModule", "RedisStartupError"]


class RedisStartupError(RuntimeError):
    """``RedisModule(startup_check="ping")`` could not reach Redis; the worker
    does not start. The message never names the address or the credentials."""


class Redis(Resource):
    """One worker's Redis pool.

    ``cache`` is a ``RedisCache`` over the same pool: bounded values, native
    hashes, ``HashRecord`` and ``ValueRecord`` typed by a ``Schema``, and
    ``apublish``. A failure there raises ``CacheUnavailable`` (503) or
    ``CacheCommandError``. The pool belongs to the event loop that first uses it;
    use from another loop raises ``RuntimeError``. After ``aclose`` every command
    raises ``CacheUnavailable``."""

    def __init__(
        self,
        url: str | Secret,
        *,
        tls: bool | None = None,
        pool_size: int = 8,
        timeout: float | timedelta = 2.0,
        max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES,
    ) -> None:
        text = url.reveal() if isinstance(url, Secret) else url
        self.cache = RedisCache(
            text,
            tls=tls,
            pool_size=pool_size,
            timeout=timeout,
            max_value_bytes=max_value_bytes,
        )

    async def aping(self) -> bool:
        """``True`` when Redis answers ``PING``; ``False`` for any failure."""
        return await self.cache.aping()

    async def aclose(self) -> None:
        await self.cache.aclose()

    def bind_loop(self) -> None:
        """Pin the pool to the running event loop; a no-op on a thread without
        one. Raises ``RuntimeError`` when another loop already uses it."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self.cache._bind_loop()

    async def run(self, operation: Awaitable[T], op: str, target: str = "") -> T:
        """Await one native call with the cache's error mapping, loop check and
        journal entry (a masked ``target``, never a value)."""
        return await self.cache._run(operation, op, target)


class RedisModule(Module):
    """Provides the per-worker ``Redis`` pool to handlers and adapters.

    ``startup_check="none"`` (the default) never connects at startup: Redis may be
    down when a worker starts, the first use reports ``CacheUnavailable`` and use
    recovers as soon as Redis answers. ``"ping"`` pings in the lifespan and raises
    ``RedisStartupError``, so the worker does not start without Redis. ``url``
    is kept as a ``Secret``."""

    name = "redis"

    def __init__(
        self,
        url: str | Secret,
        *,
        tls: bool | None = None,
        pool_size: int = 8,
        timeout: float | timedelta = 2.0,
        max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES,
        startup_check: str = "none",
    ) -> None:
        if startup_check not in ("none", "ping"):
            raise ValueError('startup_check must be "none" or "ping"')
        self._url = url if isinstance(url, Secret) else Secret(url)
        self._make = partial(
            Redis,
            self._url,
            tls=tls,
            pool_size=pool_size,
            timeout=timeout,
            max_value_bytes=max_value_bytes,
        )
        self.startup_check = startup_check
        self._make()  # refuses a bad URL or limit now; opens nothing

    @classmethod
    def from_settings(cls, settings: object) -> RedisModule:
        """The module for ``settings.redis`` (a ``settings.RedisSettings``: url,
        pool_size, timeout and startup_check), so
        ``Hinoki(settings=..., modules=[RedisModule])`` works."""
        group = getattr(settings, "redis", None)
        if group is None or not hasattr(group, "url"):
            raise TypeError(
                "RedisModule needs a `redis: RedisSettings` field in the "
                "application's settings"
            )
        return cls(
            group.url,
            pool_size=group.pool_size,
            timeout=group.timeout,
            startup_check=group.startup_check,
        )

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        redis = self._make()
        try:
            if self.startup_check == "ping" and not await redis.aping():
                raise RedisStartupError("Redis is unreachable at startup") from None
            ctx.provide(Redis, redis)
            yield
        finally:
            await redis.aclose()
