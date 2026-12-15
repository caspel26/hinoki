# Redis

`from hinoki.redis import Redis, RedisModule, RedisStartupError`. The [Redis guide](https://hinoki.caspel.dev/dev/redis.md) explains the contract and the failure behavior.

- `hinoki.redis.RedisModule(...)`: Provides the per-worker ``Redis`` pool to handlers and adapters. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.redis.RedisModule)

- `hinoki.redis.Redis(url: 'str | Secret', *, tls: 'bool | None' = None, pool_size: 'int' = 8, timeout: 'float | timedelta' = 2.0, max_value_bytes: 'int' = 1048576) -> 'None'`: One worker's Redis pool. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.redis.Redis)

- `hinoki.redis.RedisStartupError`: ``RedisModule(startup_check="ping")`` could not reach Redis; the worker does not start. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.redis.RedisStartupError)

- `hinoki.sessions.RedisSessionStore(redis: 'Redis | None' = None, *, prefix: 'str' = 'hinoki:sessions') -> 'None'`: Shared store in Redis: every worker and host sees the same sessions. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.sessions.RedisSessionStore)

- `hinoki.ratelimit.RedisRateLimit(limit: 'int', window: 'float', *, storage: 'RedisLimits | None' = None, **options: 'Unpack[RateLimitOptions]') -> 'None'`: ``RateLimit`` counted in the worker's ``Redis`` (``RedisModule``): at most ``limit`` requests per ``window`` seconds for one key, shared by every worker and…. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.ratelimit.RedisRateLimit)

- `hinoki.ratelimit.RedisLimits(prefix: 'str' = 'hinoki:rl:', timeout: 'float' = 0.5) -> None`: Buckets in the worker's ``Redis`` (``RedisModule``), shared by every worker and host. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.ratelimit.RedisLimits)

- `hinoki.ratelimit.RateLimitOptions`: The ``RateLimit`` keyword options other than ``storage``. [reference](https://hinoki.caspel.dev/dev/reference/redis/#hinoki.ratelimit.RateLimitOptions)
