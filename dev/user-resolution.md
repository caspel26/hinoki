# Load your application's user

A token often carries only an external subject (`sub`, a `uid` claim). The rest of
your application wants its own user object: its tenant, its region, its flags.
`Access(user=...)` names a function that turns the verified caller into that user.
It runs once per request, before the handler, and the result is `Caller.user` for
every consumer: handler parameters, `Request.user`, [rate limit
policies](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action), generated CRUD and its hooks, and
WebSocket actions. The provider stays an unmodified `ClaimsJWTAuth`, so Rust still
verifies the token.

## Look the user up by a unique column

`lookup_user(model, column)` is the declarative form. It selects the row of `model`
whose unique `column` equals `Caller.id`:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/security.py
from collections.abc import Sequence
from typing import ClassVar

from hinoki import Access
from hinoki.auth import Permission
from hinoki.crypto import ClaimsJWTAuth, JWTKey
from hinoki.resources import lookup_user

from .models import Account


class NotesPermission(Permission):
    WRITE = "notes:write"


class Tokens(ClaimsJWTAuth):
    keys: ClassVar[Sequence[JWTKey]] = (
        JWTKey("2026-11", "HS256", b"0123456789abcdef0123456789abcdef"),
    )  # read the key from a Secret in a real application
    issuer = "https://idp.example.com/"
    audience = "notes"


tokens = Tokens()
# Caller.user is the Account whose unique "subject" column equals Caller.id.
member = Access(auth=tokens, user=lookup_user(Account, "subject"))
writer = Access(
    auth=tokens,
    permissions=[NotesPermission.WRITE],
    user=lookup_user(Account, "subject"),
)
```

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# notes/accounts.py
from hinoki import Caller, http

from .models import Account
from .schemas import AccountOut
from .security import member


@http.get("/me", access=member)
async def me(caller: Caller[Account]) -> AccountOut:
    return AccountOut.from_model(caller.user)
```

`column` must be the primary key or a `field(unique=True)` column of a concrete
model, of kind `str`, `int` or `uuid`, so one subject maps to at most one row;
anything else raises `RegistrationError` when the policy is declared. To key on a
verified claim instead of `Caller.id`, pass `claim="uid"`: a missing claim, or one
of the wrong type, means no user. An integer column matches only the canonical
decimal spelling of a signed 64-bit value (`"7"`, not `"007"`, `"+7"` or a number
past 19 digits) and a `uuid` column only the hyphenated form (`"urn:uuid:..."`,
braces and bare hex do not match), so one row answers to one subject string;
any other spelling is `403 unknown_user`. The lookup is one `Account.aget_or_none(...)`
read.

## Write your own resolver

A function works for any lookup the declarative form cannot express. It takes the
verified `Caller` and returns the user, or `None`:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
from hinoki import Access, Caller

from .models import Account
from .security import tokens


async def load_account(caller: Caller[None]) -> Account | None:
    return await Account.filter(subject=caller.id, active=True).afirst()


member = Access(auth=tokens, user=load_account)
```

The resolver may be `async def`, a plain `def` (it runs on the bounded sync
executor, as a provider's hook does) or a hashable callable object. It receives
the caller after signature, expiry, issuer, audience and permission checks, never
the raw credentials. Return the user object, not a `Caller`: a `Caller` is a
programming error and answers `500`. Permissions and claims always come from the
provider.

## What happens, in order

1. The provider authenticates: no or invalid credential is `401`. The resolver is
   not called.
2. The policy checks permissions: a caller without one is `403 forbidden`. The
   resolver is not called.
3. The resolver runs. `None` is `403` with code `unknown_user` and the message "No
   user of this application matches the credential."
4. The [rate limit policy](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action) runs and sees the
   same `Caller`, so it can limit per account.
5. Negotiation, body, validation, the transaction and the handler follow.

Because step 3 runs before step 5, a valid token whose subject has no user row
answers `403 unknown_user` even when path, query or body parameters are invalid
(which would otherwise answer `422`). If a legacy API contract requires `422`
validation errors before `403` user lookup, omit `user=` from `Access` and
resolve the user inside the handler (or a shared `API` helper) after binding.

A resolver that raises `Unauthorized` or `Forbidden` answers with that error, so an
application can refuse a disabled account with its own message. Any other exception
is a `500`. A resolver inside `execution.request_timeout` that outlasts it answers
`504`, like a slow provider. Unlike a `resolve_claims` that returns `None` (a `401`),
a verified credential without a user is a `403`: the credential is valid and
another one would not help. An [`AuthRejected`](https://hinoki.caspel.dev/dev/events.md#authentication-and-rate-limit-events)
event is emitted with the reason `"unknown_user"`.

Each request resolves once: nothing is cached across requests, so deleting or
disabling the row refuses the next request. An `atomic=True` action reads the user
before its transaction opens; a handler that must lock the row reads it again inside
the transaction (`select_for_update`). A WebSocket handshake resolves once for each
policy it authorizes. A valid token whose subject has no user is refused before the
rate limit runs, so such requests are not counted by `rate_limit=`; each one costs
one indexed lookup.

Hinoki does not create users. A resolver that provisions accounts is your own code
and it writes, so it is not provable and starts in a task on the native lane.

## Several providers and issuers

One resolver covers every provider of an `AnyOf`, and it receives each member's
`Caller`. Keep `Caller.id` unambiguous across issuers: put the verified issuer in it
(`f"{iss}|{sub}"`), or key `lookup_user(..., claim=...)` on an issuer-qualified
claim, so one subject never selects another issuer's user.

## Generated CRUD

With a resolver, `RowScope.by(...)`, `owner=` and `assign=` work on a `ClaimsJWTAuth`
policy, and hooks annotated `Caller[Account]` pass the registration check. The user
type is the resolver's: the model of a `lookup_user`, or the return annotation of a
function.

<!-- doctest: skip reason="fragment: Invoice is defined outside this block" -->
```python
from hinoki import API, Caller, crud
from hinoki.orm import QuerySet
from hinoki.resources import RowScope, from_user

invoice_scope = RowScope.by(Invoice, "tenant_id", from_user("tenant_id"))


@crud(
    Invoice,
    path="/invoices",
    read=InvoiceOut,
    create=InvoiceIn,
    access=member,
    scope=invoice_scope,
    owner="created_by",  # identity_key reads .id of Caller.user
    assign={"region": from_user("region")},
)
class Invoices(API):
    def get_queryset(self, caller: Caller[Account]) -> QuerySet[Invoice]:
        return Invoice.filter(archived=False)
```

For rows that belong to the caller, `owned_by(Note, "account_id", key=from_user("id"))` is the same scope under one name; see [rows owned by the caller](https://hinoki.caspel.dev/dev/crud-scope.md#rows-owned-by-the-caller).

## Resolve the user after parameter binding

By default (`user_timing="before_binding"`), `Access(user=...)` resolves the user before path, query, and body parameters are bound. When you want malformed UUIDs or invalid `Schema` payloads to return `422` before looking up the application user (while still enforcing `401` authentication and `403` permission checks first), pass `user_timing="after_binding"`:

<!-- doctest: skip reason="fragment: Access is defined outside this block" -->
```python
member = Access(
    auth=tokens,
    user=lookup_user(Account, "subject"),
    user_timing="after_binding",
)
```

Routes with `user_timing="after_binding"` stay on the Python pipeline (`hinoki routes --lanes` reports `post_binding_user`).

## Lanes

| Route | With `user=` |
| --- | --- |
| Python pipeline (Granian, or Kiso on Python) | The pipeline resolves. |
| Kiso handler lane, provider authenticated in Python | The pipeline resolves inside the driven coroutine. |
| Kiso handler lane, `ClaimsJWTAuth` verified by Rust | Rust verifies and answers `401`/`403`; Python then resolves and answers `403 unknown_user`. |
| Generated CRUD | Stays on the Python lane: `hinoki routes --lanes` shows `python` with the reason `user_resolver`. |

On the handler lane the resolver is judged like a provider hook. `lookup_user` and an
`async def` that only awaits stock ORM reads are driven without a task; anything
else (`asyncio.timeout`, an HTTP client) makes the route start in a task, and a
model that replaces part of the read path of `lookup_user` does too. A plain `def`
resolver moves the request to the executor.

## Test it

Seed a synthetic account and call through `ASGIClient`:

```python
from hinoki.testing import ASGIClient


async def test_unknown_subject_is_refused(app, token_for) -> None:
    async with ASGIClient(app) as client:
        known = await client.get("/me", headers=token_for("sub-alice"))
        unknown = await client.get("/me", headers=token_for("nobody"))
    assert known.status == 200
    assert unknown.status == 403
    assert unknown.body["error"] == "unknown_user"
```

See also [Authentication and access](https://hinoki.caspel.dev/dev/authentication.md), [Generate CRUD
routes](https://hinoki.caspel.dev/dev/crud-scope.md#mandatory-row-scope) and the
[authentication reference](https://hinoki.caspel.dev/dev/reference/auth.md).
