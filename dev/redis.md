# Redis

`RedisModule` owns one bounded Redis connection pool per worker and provides it
as the `Redis` resource. Two adapters count on it through the existing
protocols, with no change to handler signatures: `RedisSessionStore`
(sessions shared by every worker and host) and `RedisRateLimit` (one rate-limit
budget shared by every worker and host). The same pool serves `Redis.cache`, a
[`RedisCache`](https://hinoki.caspel.dev/dev/cache.md) with typed `HashRecord` and `ValueRecord` records.

<!-- doctest: skip reason="the example connects to a Redis server" -->
```python
from hinoki import Hinoki, http
from hinoki.ratelimit import RedisRateLimit
from hinoki.redis import RedisModule
from hinoki.sessions import RedisSessionStore, SessionModule, SessionSettings


@http.post("/auth/login", rate_limit=RedisRateLimit(5, 60))
async def login() -> dict[str, bool]:
    return {"ok": True}


app = Hinoki(
    include=[login],
    modules=[
        RedisModule("rediss://app:secret@redis.internal:6380/0"),
        SessionModule(RedisSessionStore(), SessionSettings(csrf_secret=b"x" * 32)),
    ],
)
```

## Records on the same pool

`RedisModule` provides `Redis` only: it does not make `redis.cache` the
application's cache, so a record called without one raises `CacheUnavailable`.
Pass it to the call, or give `CacheModule` a cache of its own
([cache records](https://hinoki.caspel.dev/dev/cache-records.md#using-records)):

<!-- doctest: skip reason="fragment: Otp and the Redis resource come from the application" -->
```python
code = await Otp.aget(key, cache=redis.cache)
```

## The contract

- Declaring `RedisModule` opens nothing and does no I/O; it refuses a bad URL or
  limit at once. The URL is kept as a `Secret` and never appears in a message,
  `repr` or log.
- Each worker's lifespan builds its own pool (`pool_size`, default 8, with a
  `timeout` of 2 seconds for connecting, waiting for a connection and each
  command). Workers never share a pool, and shutdown closes it: later commands
  raise `CacheUnavailable`.
- Connections open lazily on the event loop that first uses the pool. Use from
  another loop raises `RuntimeError`.
- The client is the bounded RESP2 client of `RedisCache`, in Rust. The rate-limit
  decision (the GCRA algorithm of [`RateLimit`](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action))
  runs in Rust; session logic is Python with one Lua script per write. Both cross
  Python objects at the module boundary.
- Redis Cluster and Sentinel are not supported: the scripts touch keys that are
  derived inside the script.

`startup_check="none"` (the default) lets a worker start while Redis is down: the
first use fails and use recovers by itself when Redis answers.
`startup_check="ping"` raises `RedisStartupError` in the lifespan, so the worker
does not start without Redis (the message names neither address nor credentials).

## Configure Redis from settings

Declare a `redis: settings.RedisSettings` field and pass the class itself to
`modules=`; `RedisModule.from_settings(settings)` builds the module from the
group. Constructing `RedisModule(url, ...)` explicitly keeps working.

<!-- doctest: skip reason="the example reads settings from the environment and files" -->
```python
from hinoki import Hinoki, settings
from hinoki.redis import RedisModule


class AppSettings(settings.AppSettings, prefix="NOTES_"):
    redis: settings.RedisSettings


app = Hinoki(settings=AppSettings.load(), modules=[RedisModule])
```

```toml
# settings.toml
[redis]
pool_size = 16
timeout = 1.5
startup_check = "ping"
```

```sh
NOTES_REDIS__URL_FILE=/run/secrets/redis-url
```

`url` is a secret, so it comes from `NOTES_REDIS__URL` or `NOTES_REDIS__URL_FILE`,
never from the TOML file. `pool_size` is 1 to 64 (default 8), `timeout` is more
than 0 and at most 3600 seconds (default 2.0) and `startup_check` is `none` or
`ping`. A bad value stops startup with an error that names the variable and
never the URL. The pool is lazy and bounded, so there is no `min_connections`
or `idle_timeout`: connections open on first use and stay until shutdown. The
`cache.redis` group of [`CacheSettings`](https://hinoki.caspel.dev/dev/settings.md) is separate.

## When Redis is unavailable

| Situation | Sessions | `RedisRateLimit` |
| --- | --- | --- |
| No `RedisModule` installed | `SessionModule(RedisSessionStore())` fails at startup with `ModuleGraphError`; a store with no `Redis` used directly raises `SessionUnavailable` (503) | `LookupError`, so 503, even with `on_error="open"` |
| Down at startup, `startup_check="none"` | The worker starts; each request that needs the session gets 503 | `on_error="closed"` (default): 503. `"open"`: the request is admitted and counted as failed open |
| Down on first use, or lost during an operation | 503 (`SessionUnavailable`), never an anonymous session | As above |
| A command times out | 503. The write may or may not have been applied: each script is atomic, never half applied | As above |
| Redis answers again | Requests work again, with no restart; idle connections already closed by Redis are dropped before checkout, and a transport failure evicts stale idle connections from the same pool generation without blindly retrying the failed command | Counting resumes |
| Redis restarted without its data | Sessions are gone (users sign in again); revocation tombstones are gone too | Buckets are forgotten: a fresh burst is admitted |

A session store never fails open, because an unreadable session cannot be told
apart from an anonymous visitor. Use Redis persistence or replication if a lost
session or revocation matters.

## Sessions

`SessionModule` binds the worker's `Redis` to a `RedisSessionStore()` that was
not given one, for the lifespan, and releases it at shutdown. A store serves one
worker at a time (a second concurrent binding raises `RuntimeError`); build one
store per application or pass `RedisSessionStore(redis)` explicitly.

Keys (`prefix` defaults to `hinoki:sessions`; the session token and the subject
are stored as hashes):

| Key | Content |
| --- | --- |
| `<prefix>:s:<hash>` | The session hash; Redis expires it at the earlier of its absolute and idle expiry, so `purge_expired` returns 0 |
| `<prefix>:r:<hash>` | A revocation tombstone, kept until the session's absolute expiry, so a revoked token cannot be saved back |
| `<prefix>:u:<hash>` | The tokens of one subject, for `delete_by_subject` (revoked in batches of 500) |

A tombstone is written when a session that exists is deleted. The per-subject set
has no size cap beyond the session lifetimes.

## Rate limits

`RedisRateLimit(limit, window, ...)` takes the options of
[`RateLimit`](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action), including `on_error`, `key`,
`headers` and `cost`, and `storage=RedisLimits(prefix="hinoki:rl:", timeout=0.5)`.
One Lua script advances a bucket atomically, so exactly `limit` requests are
admitted per window however many workers count; a refusal costs nothing; Redis
expires the bucket by itself, so there is no row cap and no sweep. Only a hash of
the client or caller is sent to Redis. The application clock must stay below
2^52 microseconds; a later clock makes the limiter report storage unavailable.

## Typed commands

`Redis.cache` is the `RedisCache` over the worker's pool: use `HashRecord` and
`ValueRecord` for structured values, `aget_hash`/`aset_hash` for hash fields and
`apublish` for pub/sub. Failures are `CacheUnavailable` or `CacheCommandError`, as
described in [cache values](https://hinoki.caspel.dev/dev/cache.md#failures).

<!-- doctest: skip reason="the example connects to a Redis server" -->
```python
from hinoki import http
from hinoki.redis import Redis


@http.get("/ping")
async def ping(redis: Redis) -> dict[str, bool]:
    return {"redis": await redis.aping()}
```

## Test it

The tests of Hinoki start a disposable local `redis-server` on a random loopback
port with no persistence. Use a synthetic server of your own for yours, never a
shared one.
