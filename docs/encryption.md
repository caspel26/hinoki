---
status: implemented
related:
  - authentication.md
  - authentication-jwt.md
  - reference/auth.md
---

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
  the ring while rows sealed with them remain.
* Only the column is sealed. What your application copies elsewhere is stored as
  it is: [idempotent](idempotency.md) responses, [cached values](cache.md),
  [job](jobs.md) arguments and the development request journal.
* `repr()` of a model leaves encrypted columns out.
* The text is plaintext in your process: schemas, admin pages, logs you write and
  [events](events.md) see it. List it in the admin's `masked` or leave it out of
  public schemas as you would any sensitive value.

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

The codes are those of authenticator apps: RFC 6238, HMAC-SHA1, 6 digits,
30 seconds. Make one secret per user with `totp_secret()` (20 random bytes) and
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
([rate limiting](endpoints.md#rate-limit-an-action)): six digits can be guessed.

The admin's own second factor is built in; see [the admin guide](admin.md).
