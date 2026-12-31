# Encrypt values, sign messages and check one-time codes

`hinoki.crypto` gives your own code the primitives the framework uses: a key ring
that encrypts with AES-256-GCM, HMAC-SHA256 and TOTP codes. All of them run in
the Rust core.

## Encrypt a value

A `KeyRing` holds one or more keys. Each is a `Secret` written
`<key id>:<32 random bytes in URL-safe base64>`; make one with:

```sh
python -c 'import secrets; print("k1:" + secrets.token_urlsafe(32))'
```

`seal` encrypts for a **context**, a text of your choice that says what the value
is. `open` needs the same one, so a value copied to another place does not open.

```python
import secrets

from hinoki.crypto import KeyRing, KeyRingError
from hinoki.settings import Secret

ring = KeyRing.parse(Secret("k1:" + secrets.token_urlsafe(32)))

token = ring.seal("4111 1111 1111 1111", context="card:42")
assert token.startswith("v1.k1.")
assert ring.open_text(token, "card:42") == "4111 1111 1111 1111"

try:
    ring.open(token, "card:43")
except KeyRingError:
    pass  # another context, key or altered text
```

`open` returns bytes; `open_text` decodes them. One value holds at most 65536
bytes, and the context cannot be empty.

### Rotate the key

`KeyRing.parse` takes a tuple: the first key seals, every key opens. Put the new
key first and keep the old one while anything it sealed remains.
`ring.key_id_of(token)` says which key sealed a value, so you can find and seal
again what is still on an old one.

<!-- doctest: continue -->

```python
new = Secret("k2:" + secrets.token_urlsafe(32))
old = Secret("k1:" + secrets.token_urlsafe(32))
before = KeyRing.parse(old).seal("value", "card:42")

rotated = KeyRing.parse((new, old))
if rotated.key_id_of(before) != rotated.active:
    before = rotated.seal(rotated.open(before, "card:42"), "card:42")
assert rotated.key_id_of(before) == "k2"
```

## Encrypt a model column

`field(encrypted=True)` on a `str` or `str | None` column keeps the text in the
model and the sealed value in the database. The key ring belongs to the database:
set `database.encryption_keys` (one `Secret`, or a tuple with the sealing key
first), or pass `keyring=` to `Database.connect` or `DatabaseModule`.

```python
import asyncio
import secrets
import tempfile

from hinoki.crypto import KeyRing
from hinoki.db import Database
from hinoki.orm import Model, field, use_database
from hinoki.settings import Secret


class Patient(Model, table="patients"):
    id: int = field(primary_key=True)
    ssn: str = field(encrypted=True, max_length=16)


async def main() -> None:
    ring = KeyRing.parse(Secret("k1:" + secrets.token_urlsafe(32)))
    with tempfile.TemporaryDirectory() as folder:
        database = await Database.connect(f"sqlite://{folder}/db", keyring=ring)
        try:
            await database.aexecute(
                "CREATE TABLE patients (id INTEGER PRIMARY KEY, ssn TEXT NOT NULL)"
            )
            with use_database(database):
                await Patient.acreate(id=1, ssn="RSSMRA80A01H501U")
                assert (await Patient.aget(id=1)).ssn == "RSSMRA80A01H501U"
            (row,) = await database.afetch("SELECT ssn FROM patients")
            assert row["ssn"].startswith("v1.k1.")
        finally:
            database.close()


asyncio.run(main())
```

Every ORM write seals (`create`, `save`, bulk writes, `upsert`, queryset
`update`, generated CRUD) and every row read as a model opens. `max_length` and
your validators see the text; one value holds at most 65536 bytes. Migrations
make the column an unbounded text type, because the sealed value is longer than
the text.

The database cannot compare sealed text, so these are refused:

* a primary key, `unique`, `index`, `@db.unique`, `@db.indexed`, `@db.ordered_by`;
* every filter except `__isnull`, ordering, grouping and aggregates, also through
  a relation;
* a `FilterSet`, a `RowScope`, `crud(owner=...)`, `own_rows(...)`, or an admin
  `search`, `filters`, `ordering`, `sort_fields` or tab that names the column.

Each value is sealed for `<table>.<column>`, so text copied into another column
does not open. It is **not** bound to its row: someone who can write to the
database can copy a value from one row to another in the same column. Renaming
the table or the column makes old values unreadable unless you keep the old name
with `field(encrypted=True, context="patients.ssn")`.

What else to know:

* Without a key ring, reading or writing the column raises `RuntimeError`; a
  value that does not open raises `KeyRingError`.
* Raw SQL (`afetch`, `aexecute`) sees and writes the stored text as it is.
* Migrations do not record `encrypted`. Adding it to a column that already holds
  plain text does not encrypt it: those rows fail to open until you rewrite them.
  Removing it hands you the sealed text as the value, and a plan that then narrows
  the column (a `max_length`) would cut it: decrypt the rows first.
* Saving a row does not move unchanged values to a newer key. Keep old keys in
  the ring while rows sealed with them remain, or
  [move the rows](https://hinoki.caspel.dev/dev/encryption.md#move-rows-to-a-new-key).
* Only the column is sealed. What your application copies elsewhere is stored as
  it is: [idempotent](https://hinoki.caspel.dev/dev/idempotency.md) responses, [cached values](https://hinoki.caspel.dev/dev/cache.md),
  [job](https://hinoki.caspel.dev/dev/jobs.md) arguments and the development request journal.
* `repr()` of a model leaves encrypted columns out.
* The text is plaintext in your process: schemas, admin pages, logs you write and
  [events](https://hinoki.caspel.dev/dev/events.md) see it. List it in the admin's `masked` or leave it out of
  public schemas as you would any sensitive value.

## Look up an exact value

`field(hash_of="email")` adds a column that follows an encrypted one with a keyed
hash (HMAC-SHA256, 64 hex characters), so that an exact value can be found. It
needs its own keys, `database.hash_keys` or `hash_keyring=`, in the same
`<key id>:<32 bytes>` form as the encryption keys. Do not reuse them.

```python
import asyncio
import secrets
import tempfile

from hinoki.crypto import KeyRing
from hinoki.db import Database
from hinoki.fields import Field
from hinoki.orm import Model, field, use_database
from hinoki.settings import Secret


class Account(Model, table="accounts"):
    id: int = field(primary_key=True)
    email: str = field(encrypted=True, constraints=Field(strip=True, lower=True))
    email_hash: str | None = field(hash_of="email", index=True)


def ring(kid: str) -> KeyRing:
    return KeyRing.parse(Secret(f"{kid}:{secrets.token_urlsafe(32)}"))


async def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        database = await Database.connect(
            f"sqlite://{folder}/db", keyring=ring("k1"), hash_keyring=ring("h1")
        )
        try:
            await database.aexecute(
                "CREATE TABLE accounts (id INTEGER PRIMARY KEY, "
                "email TEXT NOT NULL, email_hash TEXT)"
            )
            with use_database(database):
                await Account.acreate(id=1, email="Ann@Example.test")
                wanted = Account.hashes("email_hash", "ann@example.test")
                found = await Account.filter(email_hash__in=wanted).aget()
                assert found.email == "ann@example.test"
        finally:
            database.close()


asyncio.run(main())
```

`hashes(column, value)` returns one hash per hash key, after the source column's
own `strip`, `lower` or `upper`, so use it with `__in`. Matching is exact: if
case or spacing must not matter, declare it on the source column.

* The source is an encrypted column of the same model. The hash column is
  `str | None`; it is `None` when the source is.
* The ORM fills it on every write of the source, replacing any value you give.
  Updating it alone raises `FieldError`. Generated CRUD refuses a write schema
  that accepts it and the admin shows it read-only. Raw SQL does not fill it.
* `assign=`, `owner=` and row scopes cannot name it.
* It can be `unique` or indexed, and be a conflict target. While two hash keys are
  in use a row written under the old one has a different hash, so uniqueness,
  upserts on the hash and get-or-create by it can miss it until you move the rows.
* Equal values have equal hashes: someone who reads the table learns which rows
  hold the same value. Hash only what you must look up.
* `context=` works as for encrypted columns; the default is `<table>.<column>` of
  the hash column.

## Move rows to a new key

`await Model.areencrypt()` (`reencrypt()` in sync handlers) rewrites every row,
soft-deleted ones included, that is not on the first encryption or hash key, and
fills missing hashes, for example after adding `hash_of` to a table with data. It
returns how many rows changed. `updated_at`, status tracks, hooks and events are
left alone.

1. Deploy the new key **last** in the list everywhere, so that every process can
   read what it will write.
2. Move it first and deploy again.
3. Run [`hinoki db reencrypt`](https://hinoki.caspel.dev/dev/cli.md#db), or `areencrypt()` for each model with
   encrypted columns, until every model reports `0`.
4. Remove the old key.

It reads `batch_size` keys at a time (500) and locks one row in its own
transaction while it rewrites it, so a concurrent write is not replaced by older
text. Called inside a transaction, the locks last until that transaction ends. It
stops with `KeyRingError`, naming the row, at a stored value that does not open,
and with `ModelError` at a row whose value another row already holds in a `unique`
hash column (written while two hash keys were in use, or found while filling
hashes): change or delete one of the two and run it again.

## Encrypt for another reader

`KeyRing` writes Hinoki's own text format. When the readers of a payload already
fix AES-GCM as `nonce || ciphertext || tag`, such as an existing mobile app, use
`aead_encrypt` and `aead_decrypt`:

```python
from base64 import b64encode
from os import urandom

from hinoki.crypto import aead_decrypt, aead_encrypt

key = urandom(32)
sealed = aead_encrypt(key, b"code,https://example.org")
assert aead_decrypt(key, sealed) == b"code,https://example.org"
payload = b64encode(sealed)
```

* The key is raw bytes of length 16, 24 or 32, which picks AES-128, 192 or 256.
  A key stored as hex text is `bytes.fromhex(...)` of it, never `.encode()`:
  32 hex characters would pass as a weak AES-256 key.
* The 12 byte nonce is generated for every call and cannot be passed in. One key
  should not encrypt more than about 2^32 payloads.
* `aad=` is authenticated and not part of the output; both sides give the same.
* A plaintext and its `aad` are each at most 1 MiB, in both directions; a longer
  one raises a `ValueError` that says so. A wrong key or `aad` and an altered
  payload raise the same `ValueError`.
* There is no key id and no context, so there is no rotation and a payload opens
  wherever its key is used. Prefer `KeyRing` when only your application reads it.

## Sign a message with HMAC

`hmac_sign` returns the HMAC-SHA256 in hex; `hmac_verify` compares in constant
time. Use them for webhook signatures and links you hand out. A key, message or
both can be text or bytes, and an empty key is refused.

A signature stays valid for as long as the key does, so a captured request or link
can be sent again. Put an expiry or a timestamp inside the signed message and check
it after `hmac_verify`.

```python
from hinoki.crypto import hmac_sign, hmac_verify

mac = hmac_sign("webhook-secret", b'{"event":"paid"}')
assert hmac_verify("webhook-secret", b'{"event":"paid"}', mac)
assert not hmac_verify("webhook-secret", b'{"event":"refunded"}', mac)
```

## Check one-time codes (TOTP)

The codes are those of authenticator apps: RFC 6238. The defaults are what most
apps assume: HMAC-SHA1, 6 digits, 30 seconds. Make one secret per user with `totp_secret()` (20 random bytes) and
store it sealed with your key ring. To enroll an app, give it the secret in
base32.

`totp_verify` returns the time step the code belongs to, accepting `window` steps
either side of now (default 1, at most 5), or `None`. A code stays valid while
its step is in the window, so **store the returned step and pass it as `after`**:
without that, a code that was seen can be used again.

```python
import base64

from hinoki.crypto import totp_code, totp_secret, totp_verify

secret = totp_secret()
shown_to_the_user = base64.b32encode(secret).decode()

code = totp_code(secret)  # what the user's app shows
step = totp_verify(secret, code, after=None)
assert step is not None
assert totp_verify(secret, code, after=step) is None  # already used
```

With several workers, make "check and store the step" one conditional database
update, so that two requests cannot both use a code. Limit attempts too
([rate limiting](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action)): six digits can be guessed.

### Other digits, periods and hashes

`totp_code` and `totp_verify` take `digits` (6 to 8), `period` (10 to 300
seconds) and `algorithm` (`"SHA1"`, `"SHA256"` or `"SHA512"`). Pass the same
values to both, and the ones the authenticator was enrolled with: an app that
ignores them shows codes that never match.

```python
from hinoki.crypto import totp_code, totp_secret, totp_verify

secret = totp_secret()
code = totp_code(secret, at=0, digits=8, period=60, algorithm="SHA256")
step = totp_verify(secret, code, at=0, digits=8, period=60, algorithm="SHA256")
assert step == 0
```

The step that `totp_verify` returns counts periods, so a stored one means nothing
under another `period`: clear or convert it when the period changes.

The admin's own second factor is built in and keeps the defaults; see [the admin guide](https://hinoki.caspel.dev/dev/admin.md).
