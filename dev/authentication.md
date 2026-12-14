# Protect endpoints with authentication and access

Every endpoint is public until you attach an `Access` policy. A policy pairs an
authentication provider (how a request proves who it is) with the permissions an
action needs. Write both once and name the policy on each private action.

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/security.py
import hashlib

from hinoki import Access, Caller
from hinoki.auth import BearerAuth, Permission

from .models import User


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class BlogPermission(Permission):
    WRITE = "posts:write"


class TokenAuth(BearerAuth[User]):
    """Looks the token's digest up in ``blog_users``; editors get the write scope."""

    async def resolve_token(self, token: str) -> Caller[User] | None:
        user = await User.aget_or_none(token_hash=hash_token(token))
        if user is None:
            return None
        scopes = frozenset({BlogPermission.WRITE}) if user.is_editor else frozenset()
        return Caller(id=str(user.id), user=user, permissions=scopes)


auth = TokenAuth()
editor = Access(auth=auth, permissions=[BlogPermission.WRITE])
reader = Access(auth=auth)
```

This is the [Blog example's security module](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/apps/blog/security.py).

## Name your permissions

Subclass `Permission`, an empty string enum, and use its members in policies and
callers. `Access` and `Caller` store each permission as its string value, so
`BlogPermission.WRITE` and `"posts:write"` match each other in checks, reprs and
logs; plain strings are still accepted. Passing one string instead of a
collection (`permissions="posts:write"`) is a `TypeError`.

## Define a provider

Pick the base class for where the credential travels and implement one hook:

| Base class | Credential | Implement |
| --- | --- | --- |
| `BearerAuth[User]` | `Authorization: Bearer <token>` | `resolve_token(token)` |
| `APIKeyAuth[User]` | the `x-api-key` header | `resolve(value)` |
| `HeaderAuth[User]` | the header named by `header` | `resolve(value)` |

The hook returns a `Caller` with a stable `id`, your user object and its
permissions, or `None` when the credential is unknown. It may be `async def` or
`def`; a synchronous hook runs on the bounded sync executor, so it may use
blocking libraries. An `async def` hook may use `asyncio.timeout`,
`asyncio.wait_for` or anything else that needs the current task; on Kiso's
native lane such a hook makes its routes start in an asyncio task, within the
limits listed under [guards that need a task](https://hinoki.caspel.dev/dev/kiso.md#the-native-handler-lane).

## Attach a policy

Name the policy with `access=` on the HTTP decorator and annotate a
`Caller[User]` parameter to receive the authenticated caller:

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/drafts.py
from hinoki import Caller, http

from .models import Post, User
from .schemas import PostCreate, PostOut
from .security import editor


@http.post("/drafts", status=201, access=editor, atomic=True)
async def create_draft(data: PostCreate, caller: Caller[User]) -> PostOut:
    post = await Post.acreate(
        data,
        author_id=caller.user.id,
        publication_id=caller.user.publication_id,
    )
    return PostOut.from_model(post, author_name=caller.user.name)
```

Take the owner from `caller.user`, never from the request body. Permissions say
*what* a caller may do; whether a given row is theirs is still your query (the
Blog's `owned_post` helper in
[`api.py`](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/apps/blog/api.py)
shows one way).

To protect a whole group, set the policy once on a `RouteGroup`
(`RouteGroup("/invoices", access=billing_staff)`) or on an `API` class
(`class Invoices(API, path="/invoices", access=billing_staff)`); an action may
override it, and `access=None` makes one action public on purpose.

### Load your own user for a verified caller

When the credential carries only a subject, `Access(user=lookup_user(Account,
"subject"))` (or a function) loads the application's user once per request and
sets `Caller.user` to it, without replacing the provider. See [Load your
application's user](https://hinoki.caspel.dev/dev/user-resolution.md).

### Declare a public action with a reason

`access=Public("reason")` does the same and records why, so the decision is
visible in review and in `hinoki check` instead of in a central `except_` list:

```python
from hinoki import Public, http


@http.get("/idp/info", access=Public("IdP discovery is read before sign-in"))
async def idp_info() -> dict[str, str]: ...
```

The reason is one line of 8 to 200 characters; an empty or multi-line reason
raises `ValueError` when the action is declared. The action runs with no
authentication, overrides the `access` of its `RouteGroup`, and keeps its
`rate_limit`. `HNK-ACC-001` accepts it, other actions without a policy are still
reported, and `HNK-ACC-002` is unchanged. `hinoki check` prints a "Public
actions" section (JSON: a `public` list with `method`, `path`, `handler` and
`reason`), and `hinoki routes --format json` adds `public_reason`. The OpenAPI
document is unchanged: an action without a security requirement is anonymous.
`Public` is accepted by the `@http` decorators, `RouteGroup` actions,
`crud(...)` and `CrudAccess`, and WebSocket actions. `RouteGroup(access=...)` and
the application MCP endpoint refuse it with `RegistrationError`.

## What clients receive

| Request | Answer |
| --- | --- |
| No credential | `401` with a `WWW-Authenticate` challenge |
| A credential the hook rejects (returns `None`), or a value that is not `Bearer <token>` | `401` with the challenge |
| A valid caller without a required permission | `403` |
| A valid caller with no application user (`Access(user=...)`) | `403` with code `unknown_user` |
| A policy without permissions (`reader` above) | any authenticated caller passes |

A policy without permissions is legitimate ("any signed-in user"), and it is easy
to write by accident; the [rule](https://hinoki.caspel.dev/dev/rules.md) `HNK-ACC-002` asks you to list such
actions explicitly.

## Hash passwords

`hinoki.crypto.PasswordHasher` hashes and verifies with Argon2id in Rust, off the
event loop. Create it where you own its lifetime (a factory or a module) and call
`close()` at shutdown, or use it as a context manager (`with` or `async with`).
Its worker threads start on first use; a closed hasher starts them again if it
is used, and a hasher that is garbage-collected shuts them down.

```python
# blog/apps/blog/passwords.py
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from hinoki.modules import Module, Resource
from hinoki.crypto import PasswordHasher
from hinoki.modules import ModuleContext


@dataclass(frozen=True, slots=True)
class PasswordService(Resource):
    hasher: PasswordHasher


class Passwords(Module):
    name = "passwords"

    @asynccontextmanager
    async def lifespan(self, ctx: ModuleContext) -> AsyncIterator[None]:
        hasher = PasswordHasher()
        ctx.provide(PasswordService, PasswordService(hasher))
        try:
            yield
        finally:
            hasher.close()
```

Inject `PasswordService` into handlers (see [Application modules](https://hinoki.caspel.dev/dev/modules.md)):

<!-- doctest: continue -->
```python
async def change_password(new_password: str, passwords: PasswordService) -> str:
    return await passwords.hasher.ahash(new_password)


async def password_matches(
    password: str, stored: str, passwords: PasswordService
) -> bool:
    return await passwords.hasher.averify(password, stored)
```

`hash` and `verify` are the blocking forms, for scripts and seeds (`ahash` and
`averify` are the awaitable ones used above); `needs_rehash(stored)`
tells you when to rehash after a parameter change, and `random_token()` returns a
URL-safe random token for opaque credentials. When the hashing queue is full, the
hasher raises `HashingBusy`, a `503`. The Blog's
[accounts module](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/apps/blog/accounts.py)
shows a complete login with constant-time behaviour for unknown users.

## Verify JSON Web Tokens

Subclass `JWTAuth[User]`, list the keys and implement `resolve_claims`, which
turns verified claims into a `Caller` (or `None`). When `resolve_claims` accepts
a second parameter (`resolve_claims(self, claims, credentials=None)`), it also
receives the request's `Credentials` (for example to compare `credentials.headers.get("host")`
against a tenant claim; it receives `None` if `resolve_token` is called directly
outside a request). Overriding `resolve_claims` on `ClaimsJWTAuth` keeps the
route on the Python pipeline rather than Rust zero-Python auth. Read secrets from a
`settings.Secret` field and pass it as the key: `JWTKey("2026-11", "HS256", app_settings.jwt_key)` accepts `bytes`, text or a `Secret`, and the key never appears in its `repr`.

For `JWTAuth`, Rust verifies the signature and registered claims using the current key snapshot. `now()` and the configured issuer, audience, leeway (0 to 120 seconds; a provider with another value fails when it is built) and expiry policy are read for each verification. A request already verifying with a captured key snapshot finishes with that snapshot; a later verification observes key rotation. Set `cookie = "access_token"` on a `JWTAuth` or `ClaimsJWTAuth` subclass to read the token from a cookie instead of `Authorization: Bearer` (its OpenAPI scheme becomes `apiKey` in `cookie`, and `challenge` defaults to `None`). Rust does not turn token claims into a `Caller` for `JWTAuth`: the application's `resolve_claims` hook still runs for every valid token, and remains responsible for loading or rejecting the identity and deciding its permissions. Sync, async and sync functions returning awaitables follow the normal hook execution path.

Cookie authentication requires a same-origin `Origin` or `Sec-Fetch-Site` signal on unsafe HTTP methods. Unsafe cookie-backed JWT routes run through the Python request pipeline so this check is applied before authentication; safe methods can stay on Kiso's native lane. Custom `BaseAuth` providers that read cookies must set `uses_cookie = True`. Composed providers inherit the check from children held in instance attributes, lists, tuples, sets or mapping values. This check is separate from the session CSRF token used by `SessionAuth`.

### Asymmetric keys: `RS256` and `ES256`

Tokens signed by another service with its private key are verified with its public
key, given as a [JWK](https://www.rfc-editor.org/rfc/rfc7517) mapping:

```python
# notes/idptokens.py
from collections.abc import Sequence
from typing import ClassVar

from hinoki.crypto import ClaimsJWTAuth, JWTKey

IDP_KEY = JWTKey.from_jwk(
    {
        "kty": "EC",
        "crv": "P-256",
        "kid": "2026-12",
        "alg": "ES256",
        "use": "sig",
        "x": "f83OJ3D2xF1Bg8vub9tLe1gHMzV76e8Tus9uPHvRVEU",
        "y": "x_FEzRu9m36HLN_tue659LNpXW6pCyStikYjKIWI5a0",
    }
)


class IdpTokens(ClaimsJWTAuth):
    keys: ClassVar[Sequence[JWTKey]] = (IDP_KEY,)
    issuer = "https://idp.example.com/"
    audience = "notes"
```

* `from_jwk` reads `RSA` keys of 2048 to 8192 bits (`RS256`), `EC` keys on
  `P-256` (`ES256`) and `OKP` `Ed25519` keys (`EdDSA`); `algorithms=` narrows
  that list. A key with private or symmetric members, `use` other than `sig`,
  `key_ops` without `verify`, an `alg` that does not fit the key, or an unusable
  size raises `ValueError` with the reason. `x5c`, `x5u` and thumbprints are
  ignored and never fetched. PEM files are not read.
* The algorithm belongs to the key: the token's `alg` must equal it. Header
  members that name or carry a key (`jku`, `x5u`, `jwk`, `x5c`) are never used.
* An `ES256` signature is not unique: `(r, s)` and `(r, n - s)` both verify. Do not
  revoke tokens by their text or hash; use a `jti` claim.
* `RS256` and `ES256` keys only verify. With no key that can sign, `issue()`
  raises `RuntimeError`.
* A `kid` is 1 to 255 printable characters; with several keys each needs its own.
* `key.public_jwk()` returns the public JWK of an `RS256`, `ES256` or `EdDSA` key.
* An unmodified `ClaimsJWTAuth` with these keys is authenticated by Rust on the
  same routes as with HMAC keys.

### Keys from a JWKS endpoint

An identity provider publishes its current public keys as a JWKS document and
rotates them. Set `jwks` to a `JWKSSource` instead of `keys`. It fetches with an
[`HTTPClient`](https://hinoki.caspel.dev/dev/http-clients.md) of yours, so give that client to `ClientsModule`,
which closes it at worker shutdown:

```python
# notes/sso.py
from hinoki import Access, Caller, Hinoki, http
from hinoki.crypto import ClaimsJWTAuth, JWKSSource
from hinoki.http.clients import ClientsModule, HTTPClient


class IdentityProvider(HTTPClient):
    """Used for the keys only: its default headers go to the identity provider."""


idp = IdentityProvider()


class SSOTokens(ClaimsJWTAuth):
    jwks = JWKSSource(
        "https://idp.example.com/.well-known/jwks.json",
        client=idp,
        algorithms=["RS256"],
        issuer="https://idp.example.com/",
    )
    audience = "notes"


@http.get("/me", access=Access(SSOTokens()))
async def me(caller: Caller[None]) -> dict[str, str]:
    return {"id": caller.id}


app = Hinoki(include=[me], modules=[ClientsModule(idp)])
```

`algorithms` is required. The source's `issuer` and `audience`, when set, replace
the provider's for tokens verified with its keys; set an `issuer` in one of the
two places, or tokens of any issuer holding a listed key are accepted. A provider
has either `keys` or `jwks`/`keys_for`, never both.

Keys from a shared identity provider also verify tokens it issued for other
applications: set `audience` so that only yours are accepted.

The URL must be `https`, without user information or fragment; plain `http` is
accepted only for `localhost`, `127.0.0.1` and `[::1]`. A client with
`TLS(verify=False)` is refused for any other host. A client with default `headers` or a client
certificate is refused too, because every JWKS host would receive them: give the
sources a dedicated `HTTPClient`. Building a source or the
application, and `hinoki check`, fetch nothing; a refused setting fails at import.

| Setting | Default (range) | Meaning |
| --- | --- | --- |
| `ttl` | 300 s (30 to 86400) | How long fetched keys are used before they are fetched again |
| `min_refresh` | 30 s (1 to 3600, at most `ttl`) | The shortest time between two fetches, whatever tokens arrive |
| `stale_for` | 3600 s (0 to 86400) | How long past `ttl` the keys are still used while fetching fails |
| `max_keys` | 64 (1 to 256) | A document with more entries is refused |
| `max_bytes` | 65536 (1024 to 1048576) | A larger response is refused |
| `timeouts` | connect 2 s, read 5 s, total 5 s (total at most 60 s) | Bounds of one fetch |

A fetch is one `GET` without retries or redirects. It runs when a request needs
it: on first use, after `ttl`, or for a `kid` the cached keys do not hold.
Requests that arrive meanwhile on the same event loop wait for that single fetch.
Cancelling one of them (its deadline, or shutdown) leaves the fetch to the others;
cancelling the last one cancels it, and the next fetch still waits for
`min_refresh`. Each worker process has its own cache. Keys removed by the identity provider stay accepted until the next
successful fetch, so up to `ttl`, and up to `ttl + stale_for` if it cannot be
reached: lower both to revoke faster.

Document entries that cannot be used (another type or algorithm, `use: enc`,
private material, a short key) are skipped. Keys that share a `kid` are all skipped (a token
could not say which it means). The whole document is refused when several keys lack a
`kid`, or when none is usable.

| Situation | Answer |
| --- | --- |
| Malformed token, `crit` or `zip`, wrong `alg`, bad signature, expired, wrong `iss` or `aud` | `401` |
| Unknown `kid`, still unknown after a permitted fetch, or no fetch permitted yet | `401` |
| `keys_for` returns `None` | `401` |
| `keys_for` raises, or returns something else | `500` |
| Fetch fails and cached keys are within `ttl + stale_for` | The cached keys are used; a warning is logged |
| Fetch fails and there are no usable keys | `503` `auth_unavailable` (`KeysUnavailable`) |

While a source with no usable keys waits for `min_refresh` it answers `503`
without fetching. So does a request on a second event loop of the same process
that arrives during the first fetch. `KeysUnavailable` is not an
`Unauthorized`: it ends an `AnyOf` chain, even with `on_invalid="continue"`, and
emits no `AuthRejected` event. Logs carry the URL without its query and a short
reason, never the document, a token, claims or the token's `kid`.

### Choose keys for each token

Override `keys_for(token, credentials)`, `async def` or plain `def`, to return a
`KeySet`, a `JWKSSource` or `None` (refuse). `token` is an `UnverifiedToken`
(`algorithm`, `kid`, `claims`, `issuer`): **nothing in it has been verified**, and
anyone can write it. Use it only to look up keys you already trust.

* Never build a URL from the token (`iss`, `kid`, `jku`, `x5u`): map an issuer to
  a URL through your own list or table, otherwise a caller chooses what your
  server fetches and which keys it believes.
* `JWKSCache.source(url, issuer=...)` returns one cached source per URL, issuer
  and audience, and requires the issuer its tokens must name.
* `credentials` are the request's, and `None` when your code calls
  `resolve_token` itself.
* With several issuers, each controls its own claims. Make `Caller.id` include
  the verified issuer, and grant only the permissions that issuer may grant.

```python
# notes/tenants.py
from typing import Any, ClassVar

from hinoki import Access, Caller, Hinoki, http
from hinoki.auth import Credentials
from hinoki.crypto import ClaimsJWTAuth, JWKSCache, JWKSSource, UnverifiedToken
from hinoki.http.clients import ClientsModule, HTTPClient

idp = HTTPClient()
TENANTS = {"https://acme.idp.example.com/": "https://acme.idp.example.com/jwks.json"}


class TenantTokens(ClaimsJWTAuth):
    sources: ClassVar[JWKSCache] = JWKSCache(client=idp, algorithms=["RS256", "ES256"])
    audience = "notes"

    async def keys_for(
        self, token: UnverifiedToken, credentials: Credentials | None
    ) -> JWKSSource | None:
        issuer = token.issuer  # unverified: only a lookup key
        if issuer is None or issuer not in TENANTS:
            return None
        return self.sources.source(TENANTS[issuer], issuer=issuer)

    def resolve_claims(self, claims: dict[str, Any]) -> Caller[None] | None:
        caller = super().resolve_claims(claims)
        if caller is None:
            return None
        # Two tenants may use the same "sub", and no tenant grants permissions.
        return Caller(f"{claims['iss']}|{caller.id}", None, claims=claims)


@http.get("/tenant/me", access=Access(TenantTokens()))
async def tenant_me(caller: Caller[None]) -> dict[str, str]:
    return {"id": caller.id}


app = Hinoki(include=[tenant_me], modules=[ClientsModule(idp)])
```

The cache keeps at most `max_sources` sources (128, up to 10000; the least
recently used leaves first) and all of them together fetch at most
`fetches_per_minute` times a minute (60, up to 600); a source denied by that
budget behaves as one waiting for `min_refresh`. Refetches caused by a token
that names an unknown `kid` (input anyone can send) draw on a smaller budget of
their own, a quarter of `fetches_per_minute`, so they cannot keep a cold or
expired source from loading its keys. A fetch abandoned before it answers does
not use up `min_refresh`. The other settings are those of
`JWKSSource`. `KeySet(keys, issuer=..., audience=...)` and
`KeySet.from_jwks(document, algorithms=[...])` give fixed keys without a fetch.

A provider that sets `jwks` or overrides `keys_for` is authenticated in Python on
both servers, including on Kiso's native lane; Rust still verifies the signature.

### Test a provider that fetches keys

Replace the source with one that uses `HTTPClient.fake`, and sign test tokens
with an `EdDSA` key whose public JWK the fake publishes. Replacing the client in
`ClientsModule` alone is not enough: the source holds its own reference.

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes_tests/sso_test.py
import pytest

from hinoki.crypto import ClaimsJWTAuth, JWKSSource, JWTKey
from hinoki.http.clients import FakeReply, HTTPClient
from hinoki.testing import ASGIClient
from notes.sso import SSOTokens, app

SIGNER = JWTKey("test", "EdDSA", b"t" * 32)


class Signer(ClaimsJWTAuth):
    keys = (SIGNER,)
    issuer = "https://idp.example.com/"
    audience = "notes"


async def test_a_token_of_the_identity_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = FakeReply(json={"keys": [SIGNER.public_jwk()]})
    source = JWKSSource(
        "https://idp.example.com/.well-known/jwks.json",
        client=HTTPClient.fake({("GET", "/.well-known/jwks.json"): published}),
        algorithms=["EdDSA"],
        issuer="https://idp.example.com/",
    )
    monkeypatch.setattr(SSOTokens, "jwks", source)
    headers = {"authorization": f"Bearer {Signer().issue({'sub': 'ada'})}"}
    async with ASGIClient(app) as client:
        reply = await client.get("/me", headers=headers)
    assert (reply.status, reply.body) == (200, {"id": "ada"})
```

## Claims-only tokens on the native lane

`ClaimsJWTAuth` is a `JWTAuth` whose caller comes from the token alone: `sub` (a
non-empty string) becomes `Caller.id`, the claim named by `scope_claim` (default
`scopes`, a list of strings) becomes the permissions, and `Caller.user` is `None`.
No database lookup happens, so a token cannot be revoked before it expires: keep
lifetimes short. To get your own user object, add `user=lookup_user(...)` to the
`Access`: Rust still verifies the token and answers `401` and `403`, and Python then
loads the user and answers `403 unknown_user` for a subject without one (see
[Load your application's user](https://hinoki.caspel.dev/dev/user-resolution.md)).

```python
# notes/tokens.py
from collections.abc import Sequence
from typing import ClassVar

from hinoki import Access, Caller, Schema, http
from hinoki.auth import Permission
from hinoki.crypto import ClaimsJWTAuth, JWTKey


class NotesPermission(Permission):
    WRITE = "notes:write"


class Tokens(ClaimsJWTAuth):
    keys: ClassVar[Sequence[JWTKey]] = (
        JWTKey("2026-11", "HS256", b"0123456789abcdef0123456789abcdef"),
    )  # read the key from a Secret in a real application
    issuer = "https://api.example.com"
    audience = "notes"


class WhoAmI(Schema):
    id: str
    permissions: list[str]


tokens = Tokens()
writer = Access(auth=tokens, permissions=[NotesPermission.WRITE])


@http.get("/me", access=writer)
async def me(caller: Caller[None]) -> WhoAmI:
    return WhoAmI(id=caller.id, permissions=sorted(caller.permissions))
```

`tokens.issue({"sub": "u1", "scopes": ["notes:write"]}, ttl=900)` signs with the
first key that can sign and sets `iat`, `exp`, and `iss`/`aud` when configured.

### The policies of the billing examples {#billing-policies}

The endpoint, CRUD and transaction guides import `billing_staff` and
`billing_admin` from one module. Declare the policies once and import them
wherever an action or `RouteGroup` names them:

```python
# notes/security.py
from collections.abc import Sequence
from typing import ClassVar

from hinoki import Access
from hinoki.auth import Permission
from hinoki.crypto import ClaimsJWTAuth, JWTKey


class BillingPermission(Permission):
    MANAGE = "billing:manage"
    ADMIN = "billing:admin"


class StaffTokens(ClaimsJWTAuth):
    keys: ClassVar[Sequence[JWTKey]] = (
        JWTKey("2026-11", "HS256", b"0123456789abcdef0123456789abcdef"),
    )  # read the key from a Secret in a real application


tokens = StaffTokens()
billing_staff = Access(auth=tokens, permissions=[BillingPermission.MANAGE])
billing_admin = Access(auth=tokens, permissions=[BillingPermission.ADMIN])
```

A token from `tokens.issue({"sub": "u1", "scopes": ["billing:manage"]}, ttl=900)`
passes `billing_staff`; without a token the answer is `401`, and with a token
that lacks the permission it is `403`.

Generated CRUD routes protected by an unmodified `ClaimsJWTAuth` can run on the native lane. Rust only admits requests: a single `Authorization: Bearer <token>` header whose token verifies (signature, expiry, issuer, audience, `sub`) and carries every required permission goes straight to the native action. Every other request, including a missing, malformed, expired, forged or under-privileged one, is handed to the Python pipeline, which answers exactly as it does without the native lane (`401` with the challenge, or `403`). With `owner` and `identity_key = caller_id`, create, update and delete are native too: Rust sets the owner column from `sub`, and update/delete are constrained to rows that `sub` owns. Foreign or missing rows, and MySQL/MariaDB, are answered by the Python pipeline. A subclass that overrides a method, a modified instance, or any other auth class keeps the route on Python. The route's key, issuer, audience, leeway and permission snapshot is rechecked about once per second; reassigning them disarms the native plan until the worker restarts, so a rotation reaches native routes after that interval, not per verification. `hinoki routes --lanes` shows which lane each route uses.

Rust verifies the token on these routes too: a handler route protected by an unmodified `ClaimsJWTAuth` (not generated CRUD) is authenticated by Rust, which admits the caller or answers `401` or `403` itself with the same body and `WWW-Authenticate` challenge as Python, in the same order relative to path/query errors, the rate limit and body validation. Rust defers to Python for anything it cannot decide identically: several `Authorization` headers, a value that is not a plain `Bearer <token>`, or a request Rust already found malformed. A rate limit still runs afterwards in Python, with the admitted caller. Error handlers registered with `app.errors` do not apply to these answers, on either path, because they translate other exceptions. The provider and policy are checked about once per second as for CRUD routes.

## Custom multi-credential providers

When an application accepts several credential types in priority order (for example a `Bearer` session token, an external OIDC JWT, and a cookie), subclass `BaseAuth` (`from hinoki.auth import BaseAuth, Credentials`):

* `credentials.headers` has lowercased header names; `credentials.cookies` is the parsed `Cookie` header (first value of a repeated name, quotes removed), see [cookies](https://hinoki.caspel.dev/dev/cookies.md#read-the-requests-cookies). `core.extract_cookie(credentials.headers.get("cookie", ""), "cookie_name")` still reads one cookie.
* Set `uses_cookie = True` when reading a cookie. Unsafe HTTP methods then require same-origin `Origin` or `Sec-Fetch-Site` evidence. Set `uses_session = True` only when the provider also reads `Credentials.session`, which additionally requires the session CSRF token.
* Set `challenge = None` to omit `WWW-Authenticate` on `401`.
* `database_var` is active during `authenticate`, so ORM queries work directly. For HTTP clients of your own, manage the client in a worker-owned `Module.lifespan` ([modules](https://hinoki.caspel.dev/dev/modules.md)) and read it via a module-bound handle or `ContextVar`.
* Custom `BaseAuth` providers run in Python on both Granian and Kiso (Rust zero-Python auth is limited to unmodified `ClaimsJWTAuth`).

### Combine providers with `AnyOf`

`AnyOf` composes providers for one action without writing the loop yourself:

<!-- doctest: skip reason="fragment: HeaderToken is defined outside this block" -->
```python
from hinoki import Access
from hinoki.auth import AnyOf

user_auth = AnyOf(HeaderToken(), AccessToken(), CookieSession(), challenge="Bearer")
user_access = Access(auth=user_auth, permissions=["posts:read"])
```

A list (or tuple) of providers as `auth` is shorthand for `AnyOf` with its default options. Write `AnyOf` when you need `challenge` or `on_invalid`, or want to name the combination and reuse it:

<!-- doctest: skip reason="fragment: Access is defined outside this block" -->
```python
user_access = Access(auth=[HeaderToken(), AccessToken(), CookieSession()])
```

* Providers run in order; the first to return a `Caller` wins and the permissions of `Access` are then checked as usual (`403` if missing).
* A provider that returns `None` (no credential of its kind) passes the request on. One that raises `Unauthorized` (a credential that is present and wrong) stops the chain with `401`, so a bad header is never rescued by a valid cookie. `on_invalid="continue"` tries the next provider instead; if none accepts, the first rejection is answered.
* With no credential at all the answer is one `401` with one `WWW-Authenticate` header: `challenge` if given, else the first challenge a member declares, else none.
* It takes 1 to 8 providers (`TypeError` for none or a non-provider, `ValueError` for more than 8). A member with `uses_cookie = True` keeps the same-origin check on unsafe methods for every request that carries a cookie, even one authenticated by a header (the safe side).
* `AuthRejected` reports `missing` once when every provider returned `None`, and `invalid` when one rejected.
* OpenAPI lists one security requirement per member that has a scheme, which means "any of these". Members without a scheme (a cookie provider, for example) add none; if none has a scheme the operation lists no security requirement.
* An `AnyOf` runs in Python on both Granian and Kiso.

## Errors and edge cases

- Return `None` for an unknown credential; let unexpected exceptions propagate, they are server errors, not `401`.
- `JWTAuth` leeway must be 0–120 seconds; another value fails when the provider is built.
- A provider whose JWKS cannot be read and has no usable keys answers `503` `auth_unavailable`; see [keys from a JWKS endpoint](https://hinoki.caspel.dev/dev/authentication.md#keys-from-a-jwks-endpoint).
- Providers hold no per-request state: one instance serves every request and worker thread.
- A resolver in `Access(user=...)` runs after the permission check and returns the user object (never a `Caller`); `None` answers `403 unknown_user`, and an exception is a server error.
- Hinoki does not create users, sessions or permission rules: those remain your application's data and policy.
- A refusal by an access policy emits an `AuthRejected` [event](https://hinoki.caspel.dev/dev/events.md#authentication-and-rate-limit-events) (`missing`, `invalid`, `forbidden` or `unknown_user`, the route template and the method; never credentials or the requested path) when the application has a handler for it. The handler cannot change the answer. On Kiso, a route that Rust would authenticate is authenticated by Python while such a handler is registered, so the event can fire.

## See also

- [Rules](https://hinoki.caspel.dev/dev/rules.md): make "every private action has a policy" a checked promise.
- [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md): the browser-facing side of security.
- [Authentication reference](https://hinoki.caspel.dev/dev/reference/auth.md)
