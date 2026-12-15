# Cache values

`Cache` stores bounded byte values or JSON-compatible values with an explicit
finite TTL. Install a backend module and request `Cache` in the handler:

```python
from datetime import timedelta

from hinoki import Hinoki, Schema, http
from hinoki.cache import Cache, CacheModule, MemoryCache


class Summary(Schema):
    total: int


@http.get("/summary")
async def summary(cache: Cache) -> Summary:
    cached = await cache.aget_schema("summary", Summary)
    if cached is not None:
        return cached
    fresh = Summary(total=await calculate_total())
    await cache.aset_schema("summary", fresh, ttl=timedelta(seconds=60))
    return fresh


app = Hinoki(
    include=[summary],
    modules=[CacheModule(MemoryCache(max_entries=5_000, max_bytes=32 * 1024 * 1024))],
)
```

The API follows the `a` prefix rule of [sync and async code](https://hinoki.caspel.dev/dev/sync-async.md): an
awaitable method has the prefix (`aget`, `aset`, `adelete`, `aget_bytes`,
`aset_bytes`) and the same name without it is the blocking twin (`get`, `set`,
`delete`, `get_bytes`, `set_bytes`). `aget_schema`, `aset_schema` and `aget_or_set`
are async only. A sync handler uses the blocking methods. The memory backend calls
its Rust cache directly; the database backend bridges its blocking methods to the
worker event loop, so use those in a Hinoki sync handler, hook or command, or
inside [`app.blocking()`](https://hinoki.caspel.dev/dev/sync-async.md#scripts-and-other-synchronous-code). Calling a bridged blocking method anywhere else raises
`RuntimeError` with both names, on the event loop and in a thread without a
Hinoki sync context:

```text
`ValueRecord.get` was called on the event loop; await `ValueRecord.aget` instead
`ValueRecord.get` needs a Hinoki sync context (a sync handler, hook, command or `with app.blocking():`); in async code await `ValueRecord.aget`
```

<!-- doctest: continue -->
```python
class Visits(Schema):
    count: int


@http.get("/visits")
def visits(cache: Cache) -> Visits:  # a plain def runs on the sync executor
    seen = cache.get("visits")  # blocking twin of ``await cache.aget("visits")``
    count = seen if isinstance(seen, int) else 0
    cache.set("visits", count + 1, ttl=timedelta(minutes=5))
    return Visits(count=count)
```

`get` and `aget` return `None` for a miss or expired value. `None` cannot be stored as a
JSON value because that would make a stored null indistinguishable from a miss;
use a tagged object if the application needs that distinction. `set` and `aset` always
require a TTL between a positive value and 366 days. Keys are UTF-8 strings of
1–256 bytes without NUL. `cache.namespace("users")` returns a view that prefixes
keys and enforces the same full-key limit. The view delegates to its cache, so a
namespace taken from a `DatabaseCache` follows that cache's worker binding and
cleanup.

### Per-namespace and per-call value size bounds

Values default to at most 1 MiB (`max_value_bytes`). To store or read larger
records without raising the backend-wide default, pass `max_value_bytes=` to
`cache.namespace(...)` or to an individual byte, JSON, schema or `aupdate_bytes`
call:

<!-- doctest: skip reason="fragment: cache is defined outside this block" -->
```python
exports = cache.namespace("exports", max_value_bytes=2 * 1024 * 1024)
await exports.aset_bytes("report", payload, ttl=300)
await exports.aget_bytes("report")

# Or for one call on the base cache:
await cache.aset_bytes("big", payload, ttl=300, max_value_bytes=2 * 1024 * 1024)
await cache.aget_bytes("big", max_value_bytes=2 * 1024 * 1024)
```

The effective limit resolves as per-call override, then namespace limit (nested
namespaces inherit their parent's limit unless overridden), then the backend's
`max_value_bytes`. Reads and pops obey the same resolved limit without deleting
an oversized entry, so reading or popping a 2 MiB value through the base cache
or a narrower namespace view raises `CacheValueTooLarge` (413) and leaves the
stored key intact. Any override must be positive and within the backend's hard
ceiling, else `ValueError` is raised:

- `MemoryCache`: `MemoryCache.max_bytes`
- `DatabaseCache`: 16 MiB on SQLite and PostgreSQL, or 32,767 bytes on MySQL
  and MariaDB (where `value_hex text` holds 65,535 hex characters; default
  `max_value_bytes` also clamps to 32,767 bytes on MySQL/MariaDB)
- `RedisCache`: `MAX_REDIS_VALUE_BYTES` (`16 MiB - 64` = `16,777,152` bytes,
  reserving headroom for RESP2 reply framing within the 16 MiB client reply
  budget)

`aset_schema` stores the schema's declared fields only: `@computed_field` values
are omitted and recomputed when `aget_schema` validates the value again, so
schemas with the default `extra="forbid"` round-trip. A schema containing a
`Secret` field, including in a nested schema, is rejected with `ValueError`
instead of caching a masked or plain secret.

`aget_or_set` reads, calls its factory on a miss and writes the result. It does
not coalesce concurrent misses, so applications with expensive factories may
need their own single-flight or locking policy. Schema validation mismatches in
`aget_schema` delete the stale value and return a miss; malformed JSON raises
`CacheDecodeError`.

The [Redis module](https://hinoki.caspel.dev/dev/redis.md) provides the same pool to sessions and rate limits.

## Backends and ownership

| Backend | State and visibility | Limits and expiration |
| --- | --- | --- |
| `MemoryCache(max_entries=10_000, max_bytes=64 MiB)` | Rust `hinoki.core.MemoryCache`, owned by one worker process; not shared by other workers | Both entry count and encoded bytes are bounded; each value defaults to at most 1 MiB; monotonic TTL and clock-style eviction |
| `RedisCache(url, tls=, pool_size=8, timeout=2.0)` | A Redis server shared by every worker and service; hashes are native Redis hashes | Per-command timeout, bounded pool, replies bounded to 16 MiB; Redis expires keys |
| `DatabaseCache()` | Uses the worker's `Database`; visible across processes sharing that database | Default value limit 1 MiB; TTL is checked on read; call `purge_expired()` from scheduled maintenance |

The native memory cache is guarded by a Rust mutex, copies bytes at the Python
binding, and uses a second-chance clock for eviction. Its state is process-local;
multiple workers do not share or invalidate each other's entries. The database
backend is shared through the selected database, but has higher I/O cost and no
configured global table-size quota. Values are stored as hex text, so database
storage uses more bytes than the original payload. No periodic cleanup job is
started by Hinoki.

`CacheModule(MemoryCache(...))` needs no database. `CacheModule(DatabaseCache())`
requires the application's `DatabaseModule` and uses that worker's connection
pool. The database backend needs the `hinoki_cache` table. Apply the SQL at
`migrations_path() / "0001-initial.sql"` through an explicit reviewed project
migration; neither import nor lifespan creates a table.

### Purging expired rows from `DatabaseCache`

`DatabaseCache` checks expiration on read, so expired keys never leak stale
values, but Hinoki does not start an automatic background cleanup task. To keep
`hinoki_cache` bounded over time, schedule `await cache.purge_expired()` (or
its blocking twin `cache.purge_expired()`) from a periodic cron job, a
management script, or a recurring background job:

<!-- doctest: skip reason="fragment: cache is bound to a worker Database" -->
```python
deleted = await cache.purge_expired()
```

## Configure the cache from settings

Declare a `cache: settings.CacheSettings` field and Hinoki installs `CacheModule` for you, like the database module. With nothing set it is a `MemoryCache`:

```python
# notes/settings.py
from hinoki import settings


class ProjectSettings(settings.AppSettings, prefix="NOTES_"):
    cache: settings.CacheSettings
```

```sh
NOTES_CACHE__BACKEND=redis
NOTES_CACHE__REDIS__URL_FILE=/run/secrets/redis-url
NOTES_CACHE__REDIS__POOL_SIZE=16
NOTES_CACHE__MAX_VALUE_BYTES=262144
```

A handler then asks for `Cache` as usual; nothing in it names the backend. The fields, defaults and limits are in the [settings table](https://hinoki.caspel.dev/dev/settings.md#built-in-fields-and-defaults).

- `memory` (the default) lives **in each worker process**. It is not shared between workers or hosts, so one worker's `set` is invisible to another and nothing invalidates across them. Use it for a per-process cache that may differ between workers.
- `redis` is the shared choice: every worker and host reads one server. `url` is a `settings.Secret`, shown as `**********` in `repr`, logs, error messages and `hinoki settings`.
- `database` stores values in the application's `database` group and needs the `hinoki_cache` migration ([above](https://hinoki.caspel.dev/dev/cache.md#backends-and-ownership)). Without a `database` group the application refuses to start.

Each backend has its own group (`cache.memory`, `cache.redis`). A field of a backend that is not selected, such as `NOTES_CACHE__REDIS__POOL_SIZE` with `memory`, or `redis` without a `url`, is a settings error naming the fields. Pass a `CacheModule` in `modules=` as well and the application refuses to start: use one cache. A custom `Cache` subclass is not loaded by name from settings; leave the settings group out and install it explicitly with `modules=[CacheModule(MyCache())]`.

## One-time state: pop, hashes, TTL and health

Short-lived state such as a login `state` that must be used once needs an
atomic read-and-delete. Following Hinoki's `a`-prefix convention, awaitable
methods start with `a` and their blocking twins (for sync handlers) use the
unprefixed name:

<!-- doctest: skip reason="fragment: start is defined outside this block" -->
```python
import secrets

from hinoki import Hinoki, http
from hinoki.cache import Cache, CacheModule, RedisCache

app = Hinoki(
    include=[start, callback],
    modules=[CacheModule(RedisCache("rediss://user:secret@cache.internal:6380/0"))],
)


@http.get("/login")
async def start(cache: Cache) -> None:
    state, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
    await cache.namespace("bff_login").aset_hash(
        state, {"nonce": nonce, "idp_id": "7"}, ttl=600
    )


@http.get("/callback")
async def callback(state: str, cache: Cache) -> None:
    login = cache.namespace("bff_login")  # keys "bff_login:<state>"
    fields = await login.apop_hash(state)
    if fields is None:
        raise LoginExpired()
```

- `apop_bytes(key)` / `pop_bytes(key)` and `apop(key)` / `pop(key)` (JSON)
  return the value and delete it in one step. Of any number of concurrent
  callers exactly one gets the value; the others get `None`. Memory uses the
  native atomic delete, the database backend compares-and-deletes the observed
  row, Redis uses `MULTI`/`EXEC`.
- `aset_hash(key, {"field": "text"}, ttl=...)` / `set_hash(...)` replaces the
  value; `aget_hash` / `get_hash` and `apop_hash` / `pop_hash` return a
  `dict[str, str]` or `None`. Field names and values are `str`: the caller picks
  the encoding (for example JSON text, or `"1"`/`"0"` for booleans), which is
  what lets another service read the same Redis keys. An empty mapping raises
  `ValueError` because Redis cannot store it. Memory and database caches keep a
  hash as one JSON object value; Redis keeps a real hash.
- `attl(key)` / `ttl(key)` returns the seconds left, or `None` when the key is
  missing, expired or (Redis) has no expiry.
- `aping()` / `ping()` returns `True` when the backend answers and `False`
  instead of raising when it does not, bounded by the Redis `timeout`. Use it in
  a health route.

`RedisCache` is backed by a Rust RESP2 client (`tokio` and `rustls` with
`webpki-roots` for TLS). It supports `AUTH` with user and password, `SELECT`,
TLS (`rediss://` or `tls=True`), a pool of at most `pool_size` connections
opened lazily on first use, `MULTI`/`EXEC` for atomic `apop_hash` and
`aset_hash`, and a timeout on every command. Replies are size-bounded, values
are never unpickled, and connection errors never expose URLs or credentials.
Subscribing, Cluster and Sentinel are not supported. A Redis outage raises
`CacheUnavailable` after the timeout. Call `await cache.aclose()` to close the
pool yourself; `CacheModule` does it at shutdown.

Use a positive `pool_size` within the native pool limit and a finite, positive
`timeout` that the native clock can represent. For example,
`RedisCache("redis://cache.internal", pool_size=0)` raises `ValueError`.

## Update a value without losing a concurrent write

A `get` followed by a `set` can overwrite what another worker stored in between. `aupdate_bytes(key, update, ttl=...)` (blocking: `update_bytes`) calls `update` with the stored bytes, or `None` when the key is missing, and stores the result only if the value is still the one `update` saw. Otherwise it calls `update` again with the newer value:

```python
from hinoki.cache import Cache


async def remember_reader(cache: Cache, reader: str) -> bytes:
    def add(old: bytes | None) -> bytes:
        names = set((old or b"").decode().split()) | {reader}
        return " ".join(sorted(names)).encode()

    return await cache.aupdate_bytes("readers", add, ttl=3600)
```

It returns the stored value and sets the new `ttl`. After `attempts` tries (default 5, from 1 to 100) it raises `CacheConflict` (409) and leaves the other writer's value. `update` can run more than once, so it should only compute: no writes, no messages. An exception it raises reaches the caller and nothing is stored. No connection or lock is held while it runs. It works on `MemoryCache`, `DatabaseCache` and `RedisCache`.

## Publish a message to Redis subscribers

`RedisCache.apublish(channel, message)` (blocking: `publish`) sends `PUBLISH` and returns the number of subscribers that received the message, so `0` means nobody was listening. `message` is `bytes` or `str` and is bounded by `max_value_bytes`. The channel name is sent exactly as written, also through `cache.namespace(...)`, which prefixes keys only:

```python
from hinoki.cache import Cache


async def notify(cache: Cache, user_id: str) -> int:
    return await cache.apublish(f"notify:{user_id}", b'{"kind": "refresh"}')
```

The other backends raise `NotImplementedError`. Hinoki does not subscribe to channels.

## Typed records (`HashRecord` and `ValueRecord`)

`HashRecord` is a `Schema` subclass with `namespace` and `ttl` class attributes
for storing typed records as hashes across Memory, Database, and Redis:

```python
from datetime import timedelta
from uuid import UUID

from hinoki.cache import HashRecord, ValueRecord


class Otp(HashRecord):
    namespace = "otp"
    ttl = timedelta(minutes=5)

    user_id: UUID
    attempts: int = 0
    verified: bool = False
```

- `acreate(key=None)` / `create(key=None)` writes the hash and sets its TTL in
  one transaction, generating a URL-safe random key when `key` is omitted.
- `aget(key)` / `get(key)` returns the validated record or `None`; `aread(key)` /
  `read(key)` raises `CacheRecordNotFound` (404) on a miss.
- `aupdate(key, **fields)` / `update(key, **fields)` validates against the
  schema and performs a partial `HSET` without rewriting untouched fields.
- `aconsume(key)` / `consume(key)` atomically reads and deletes the record.
- `adelete(key)` / `delete(key)`, `aexists(key)` / `exists(key)`,
  `areset_ttl(key)` / `reset_ttl(key)`, `aremaining_seconds(key)` /
  `remaining_seconds(key)`, and bounded `ascan(pattern="*", limit=100)` / `scan(...)`.
- `ValueRecord[T](namespace, ttl=...)` stores a `str` or JSON-encoded `Schema`
  with `aset`/`set` (supporting `nx=True` and `xx=True`), `aget`/`get`,
  `aconsume`/`consume`, `adelete`/`delete`, `aexists`/`exists`, and `attl`/`ttl`.

A `JsonValue` field keeps the JSON kind of its value (`"5"` stays a string) and
stores `None` as JSON `null` on create; as for every field, `aupdate` ignores
`None`.

### Using records

Handlers call the records directly: `CacheModule` makes the application's cache
available to them. A `ValueRecord` stores what its type argument names:
`ValueRecord[Profile](...)` stores `Profile` and `ValueRecord[str](...)` stores
`str`. `schema=` says the same thing without the type argument
(`ValueRecord("profile", ttl=60, schema=Profile)`), and without either the
record stores `str`. An annotation alone (`x: ValueRecord[Profile] =
ValueRecord(...)`) is not visible at runtime, so pass `schema=` there. A
`schema=` that contradicts the type argument, and a type argument that cannot
name one schema (`Schema` itself, a union, a string reference) without
`schema=`, raise `TypeError` on the record's first read or write.

```python
from datetime import timedelta
from uuid import UUID, uuid4

from hinoki import Hinoki, Schema, http
from hinoki.cache import (
    CacheModule,
    CacheRecordNotFound,
    HashRecord,
    MemoryCache,
    ValueRecord,
)


class Otp(HashRecord):
    namespace = "otp"
    ttl = timedelta(minutes=5)

    user_id: UUID
    attempts: int = 0


class Profile(Schema):
    name: str


profiles = ValueRecord[Profile]("profile", ttl=timedelta(minutes=10))


class OtpKey(Schema):
    key: str


class Attempts(Schema):
    attempts: int


@http.post("/users/{user_id}/otp")
async def start(user_id: UUID) -> OtpKey:
    # Writes the hash with its TTL and returns the generated key.
    return OtpKey(key=await Otp(user_id=user_id).acreate())


@http.post("/otp/{key}/attempt")
async def attempt(key: str) -> Attempts:
    otp = await Otp.aread(key)  # 404 when missing or expired
    await Otp.aupdate(key, attempts=otp.attempts + 1)  # keeps the TTL
    return Attempts(attempts=otp.attempts + 1)


@http.post("/otp/{key}/confirm")
async def confirm(key: str) -> Profile:
    otp = await Otp.aconsume(key)  # read and delete in one step
    if otp is None:
        raise CacheRecordNotFound  # another request consumed it first
    cached = await profiles.aget(str(otp.user_id))
    if cached is None:
        cached = Profile(name="Ada")
        await profiles.aset(str(otp.user_id), cached)
    return cached


app = Hinoki(include=[start, attempt, confirm], modules=[CacheModule(MemoryCache())])
```

Swap `MemoryCache()` for `RedisCache("rediss://...")` to share the records
between workers and services; the handlers do not change.

`CacheModule` binds the active cache into the request context automatically; in
tests or scripts, bind one with `with use_cache(cache):`. Schema decode errors
never include stored field values in exception messages.

## Failures

Cache failures are visible by default. `CacheUnavailable` is 503,
`CacheCommandError` is 500, `InvalidCacheKey` is 400, `CacheConflict` is 409,
`CacheValueTooLarge` is 413 and `CacheDecodeError` is 500. Invalid TTLs,
out-of-range `max_value_bytes` overrides and non-JSON values raise `ValueError`
or `TypeError` before the backend is called. A route that wants a best-effort
fallback should catch `CacheError` explicitly.

- `CacheUnavailable` carries a typed `cause` attribute (`"io"`, `"timeout"`,
  `"tls"`, `"auth"`, `"loading"`, `"protocol"`, `"contention"`, `"backend"`, or
  `"unconfigured"`, for example `current_cache()` outside a cache context or an
  unbound `DatabaseCache`) and a `reply_code: str | None` attribute. Redis
  `LOADING`, `BUSY`, `MASTERDOWN`, `TRYAGAIN` and `CLUSTERDOWN` replies map to
  `cause="loading"` with `reply_code` set to that `CacheReplyCode`; `AUTH`/`SELECT`
  handshake errors and `WRONGPASS`/`NOAUTH` replies map to `cause="auth"` with
  `reply_code` set to the normalized reply code. Failures without a Redis error
  reply (transport, timeout, TLS, protocol, contention, backend or unconfigured)
  set `reply_code=None`.
- `CacheCommandError` (500, `code="cache_command_error"`) is raised when Redis
  rejects a command with another error reply (such as `NOPERM`, `WRONGTYPE`,
  `READONLY`, `OOM` or `ERR`). It is a `CacheError` but not a
  `CacheUnavailable`, and exposes both `kind` and `reply_code` normalized to
  `^[A-Z][A-Z0-9_]{0,31}$` (otherwise `CacheReplyCode.ERR`). Well-known codes
  are members of the `CacheReplyCode` `StrEnum`. Neither `cause`, `kind` nor
  `reply_code` is placed in public `details`, and error messages, `repr`/`str`
  and logs never include keys, payloads, reply text or credentials. `aping()`
  returns `False` on both `CacheUnavailable` and `CacheCommandError` (for
  example when an ACL user lacks `PING`). On Redis 6, `EVAL` (`aupdate_bytes`)
  reports inner `WRONGTYPE` or `NOPERM` errors as `kind="ERR"`; Redis 7+
  surfaces the inner error kind directly.

```python
from hinoki.cache import (
    Cache,
    CacheCommandError,
    CacheReplyCode,
    CacheUnavailable,
)


async def read_or_fallback(cache: Cache, key: str) -> bytes | None:
    try:
        return await cache.aget_bytes(key)
    except CacheUnavailable as err:
        if err.reply_code in {CacheReplyCode.LOADING, CacheReplyCode.BUSY}:
            return None
        raise
    except CacheCommandError as err:
        if err.reply_code == CacheReplyCode.WRONGTYPE:
            return None
        raise
```

Cache injection does not add a `Request` parameter and is excluded from the
OpenAPI document and MCP input schema. A route that uses a cache still follows
the normal Python handler boundary when its cache calls are ordinary Python
awaitables; the Rust memory backend only moves byte storage, expiry and
eviction into Rust. The cache does not implement HTTP response caching, ORM
query caching, distributed invalidation, or security-sensitive rate limiting.

`HashRecord.update` validates the merged record before writing supplied fields. Concurrent updates to different fields are combined, but cross-field validators are not a transactional constraint across concurrent callers.

Redis hash updates use `EVAL` with `EXISTS` and `HSET`; the Redis user needs permission for these commands. The update preserves the existing expiration and returns false if the key no longer exists.
