# Typed cache records

`HashRecord` and `ValueRecord` store `Schema` values in a cache with a namespace and a TTL. [Cache values](https://hinoki.caspel.dev/dev/cache.md) covers the cache itself, its backends and failure behavior.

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
  `remaining_seconds(key)`, and bounded `ascan(prefix="", limit=100)` / `scan(...)`.
- `ValueRecord[T](namespace, ttl=...)` stores a `str` or JSON-encoded `Schema`
  with `aset`/`set` (supporting `nx=True` and `xx=True`), `aget`/`get`,
  `aconsume`/`consume`, `adelete`/`delete`, `aexists`/`exists`, and `attl`/`ttl`.

A `JsonValue` field keeps the JSON kind of its value (`"5"` stays a string) and
stores `None` as JSON `null` on create; as for every field, `aupdate` ignores
`None`.

### Using records

Handlers call the records directly: `CacheModule` makes the application's cache
available to them. Every method of both record classes also takes `cache=` to use
another one, such as `Redis.cache` ([Redis](https://hinoki.caspel.dev/dev/redis.md#records-on-the-same-pool)).
`ValueRecord.aset(key, value, ttl=...)` and `HashRecord.areset_ttl(key, ttl=...)`
replace the record's `ttl` for that call. A `ValueRecord` stores what its type argument names:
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
