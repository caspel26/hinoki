---
status: implemented
related:
  - endpoints.md
  - transactions.md
  - cache.md
---

# Idempotent requests (`Idempotency-Key`)

Mutating HTTP actions (`POST`, `PUT`, `PATCH`, `DELETE`, `QUERY`) can declare
an `Idempotency` policy so duplicate retries return the original answer without
re-running the handler.

## Declaring `idempotent=`

Pass `Idempotency(...)` from `hinoki.idempotency` on an action, a `RouteGroup`,
or an `API` class. As with
every class default, it reaches the handwritten actions of a `@crud` class only:
the generated actions have no `Idempotency-Key` handling.

```python
from hinoki import Hinoki, Public, Schema, http
from hinoki.idempotency import DatabaseIdempotency, Idempotency


class ChargeIn(Schema):
    amount: int


class ChargeOut(Schema):
    id: str


@http.post(
    "/charges",
    status=201,
    access=Public("payment webhook"),
    atomic=True,
    idempotent=Idempotency(
        ttl=86_400,
        required=True,
        storage=DatabaseIdempotency(),
    ),
)
async def create_charge(body: ChargeIn) -> ChargeOut:
    return ChargeOut(id="ch_1")
```

## Request validation, concurrency and replay

* **Header validation**: keys must be visible ASCII (`0x21..=0x7E`) up to
  `max_key_length` (128 by default). Malformed keys answer `400
  invalid_idempotency_key`; missing keys answer `400 missing_idempotency_key`
  when `required=True`.
* **Payload and route binding**: the SHA-256 fingerprint of method, path, query
  and raw body is stored with the key. Reusing a key with a different payload or
  route answers `422 idempotency_key_reused`.
* **In-flight concurrency**: concurrent requests with the same key answer `409
  idempotency_in_flight` (or wait up to `wait_timeout` seconds). Unhandled
  errors, 5xx answers and rolled-back transactions release the in-flight claim.
* **Replay**: completed answers up to `max_body_bytes` (1 MiB default) are
  stored for `ttl` seconds and replayed with `Idempotency-Replayed: true`.

## Storage backends

* `DatabaseIdempotency`: shared across workers via the `hinoki_idempotency_keys`
  table (`hinoki.idempotency_store.models` and `hinoki.idempotency_store.migrations`).
  Register and migrate it explicitly; importing it never mutates a database.
* `CacheIdempotency`: stores records in the active `hinoki.cache.Cache`
  (including `RedisCache`).
* `MemoryIdempotency`: bounded per-worker store for development and tests.
