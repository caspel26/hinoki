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

`JWTAuth` verifies signed tokens, with keys from your settings or a JWKS endpoint, and `ClaimsJWTAuth` runs on the native lane. See [verify JSON Web Tokens](https://hinoki.caspel.dev/dev/authentication-jwt.md).

## The policies of the billing examples {#billing-policies}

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
* Set `uses_cookie = True` when reading a cookie. Unsafe HTTP methods then require same-origin `Origin` or `Sec-Fetch-Site` evidence, or a [trusted origin](https://hinoki.caspel.dev/dev/sessions.md#trusted-origins). Name the cookie in a `cookie` class attribute too (`cookie = "session_token"`): without it, any cookie on the request, one your provider never reads included, asks for that evidence, so a `Bearer` client that sends an unrelated cookie gets `403`. Set `uses_session = True` only when the provider also reads `Credentials.session`, which additionally requires the session CSRF token.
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
* It takes 1 to 8 providers (`TypeError` for none or a non-provider, `ValueError` for more than 8). A member with `uses_cookie = True` keeps the same-origin check on unsafe methods for every request that carries its cookie (any cookie, when it declares no `cookie` name), even one authenticated by a header (the safe side). A member that reads the session, such as `SessionAuth`, likewise keeps the `X-CSRF-Token` check for every request carrying a session cookie ([sessions](https://hinoki.caspel.dev/dev/sessions.md)).
* `AuthRejected` reports `missing` once when every provider returned `None`, and `invalid` when one rejected.
* OpenAPI lists one security requirement per member that has a scheme, which means "any of these". Members without a scheme (a cookie provider, for example) add none; if none has a scheme the operation lists no security requirement.
* An `AnyOf` runs in Python on both Granian and Kiso.

## Errors and edge cases

- Return `None` for an unknown credential; let unexpected exceptions propagate, they are server errors, not `401`.
- `JWTAuth` leeway must be 0–120 seconds; another value fails when the provider is built.
- A provider whose JWKS cannot be read and has no usable keys answers `503` `auth_unavailable`; see [keys from a JWKS endpoint](https://hinoki.caspel.dev/dev/authentication-jwt.md#keys-from-a-jwks-endpoint).
- Providers hold no per-request state: one instance serves every request and worker thread.
- A resolver in `Access(user=...)` runs after the permission check and returns the user object (never a `Caller`); `None` answers `403 unknown_user`, and an exception is a server error.
- Hinoki does not create users, sessions or permission rules: those remain your application's data and policy.
- A refusal by an access policy emits an `AuthRejected` [event](https://hinoki.caspel.dev/dev/events.md#authentication-and-rate-limit-events) (`missing`, `invalid`, `forbidden` or `unknown_user`, the route template and the method; never credentials or the requested path) when the application has a handler for it. The handler cannot change the answer. On Kiso, a route that Rust would authenticate is authenticated by Python while such a handler is registered, so the event can fire.

## See also

- [Rules](https://hinoki.caspel.dev/dev/rules.md): make "every private action has a policy" a checked promise.
- [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md): the browser-facing side of security.
- [Authentication reference](https://hinoki.caspel.dev/dev/reference/auth.md)
