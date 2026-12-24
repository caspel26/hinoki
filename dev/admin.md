# Add an admin

`hinoki.admin` gives staff a list, search, create, edit, bulk actions and a dashboard for your models, behind its own sign-in page, users and per-model permissions. It ships in `hinoki-api` (no extra to install); nothing is served until you mount it with `Mount("/admin", site)`, its migrations are applied explicitly, and importing it never touches a database.

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/apps/blog/adminsite.py
from hinoki import admin

from .models import Post, User

site = admin.Admin(site="Blog Studio")


@site.admin(Post)
class PostAdmin(admin.ModelAdmin[Post]):
    columns = ("title", "published", "author_id", "created_at")
    readonly = ("created_at",)
    badges = {
        "published": {
            True: ("Published", admin.Tone.OK),
            False: ("Draft", admin.Tone.WARN),
        }
    }


site.register(User)  # a model with the default admin
```

<!-- doctest: skip reason="relative import inside the reader's project package" -->
```python
# blog/routes.py
from hinoki import Includable, Mount

from .apps.blog.adminsite import site

routes: list[Includable] = [Mount("/admin", site)]
```

The [Blog example](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/apps/blog/adminsite.py) builds a fuller site the same way, with a theme, links, a dashboard and activity; its [`routes.py`](https://github.com/caspel26/hinoki/blob/main/examples/blog/blog/routes.py) mounts it beside the API and its `hinoki.toml` registers the admin's tables as the `admin` app.

## Create the admin's tables

The admin keeps its users in eight tables of your database (seven active plus the legacy login-window table). Register them as an app, apply the migrations, then create the first user:

```sh
hinoki app add admin --models hinoki.admin.users.models --migrations hinoki.admin.users.migrations
hinoki migrations apply admin
hinoki admin create-superuser alice    # asks for the password twice
```

| Table | Migration | Holds |
| --- | --- | --- |
| `hinoki_admin_users` | `0001-initial` | Username, Argon2id password hash, active and superuser flags, last sign-in |
| `hinoki_admin_sessions` | `0001-initial` | The SHA-256 of each session token, its user, expiry and last request |
| `hinoki_admin_grants` | `0001-initial` | One row per user, model and action |
| `hinoki_admin_login_windows` | `0002-login-windows` | Fixed-window counters of earlier versions; no policy reads it any more and it can stay empty |
| `hinoki_admin_rate_limits` | `0003-rate-limits` | Buckets of `DatabaseLoginWindow` and of the second-factor attempt limits: a digest of the client and the route, and a counter state |
| `hinoki_admin_pending_sessions` | `0004-mfa` | The SHA-256 of the token of a sign-in that still owes a second factor, its user, kind and short expiry |
| `hinoki_admin_mfa` | `0004-mfa` | One row per user: the encrypted TOTP secret, the id of the key that sealed it, `pending` or `active`, and the newest accepted time step |
| `hinoki_admin_recovery_codes` | `0004-mfa` | One row per recovery code: a salted SHA-256 of the code and when it was used |

Every other user is created from the admin's Users section. `hinoki admin set-password alice` resets a password from a shell; both commands are described in [`hinoki admin`](https://hinoki.caspel.dev/dev/cli.md#admin).

## Set the signing secret

The admin signs its forms and cookies with `admin.secret` from the app's settings. Give it at least 32 random bytes through the environment:

```sh
export BLOG_ADMIN__SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `admin.secret` | none | Signing key (or comma-separated key ring, newest first), each at least 32 bytes |
| `admin.session_hours` | `12` | A session ends this long after sign-in |
| `admin.idle_minutes` | `120` | A session ends after this long without a request |
| `admin.min_password_length` | `12` | Shortest password accepted |
| `admin.theme` | none | Theme for an `Admin` that sets no `theme=`: a built-in name (`studio`, `console`, `paper`, `bento`), an [installed theme](https://hinoki.caspel.dev/dev/themes.md#installed-themes) or the path of a [theme directory](https://hinoki.caspel.dev/dev/themes.md), relative to `hinoki.toml`; unset, `[ui] theme`, else `studio` |

`Admin(secret=...)` overrides the secret and `Admin(theme=...)` the theme for one site. Both `admin.secret` and `Admin(secret=...)` support zero-downtime key rotation (the first key signs new CSRF tokens and every key verifies existing ones until the old key is removed): `admin.secret` / `ADMIN__SECRET` accepts a sequence of secrets or a comma-separated `ADMIN__SECRET` environment value (secrets containing `,` should be passed as a TOML list or Python tuple), while `Admin(secret=...)` in Python accepts a single secret or a sequence of secrets (it does not split strings on `,`). An admin with neither stops the app at startup. So does an admin served with `allowed_hosts` at its default `*` and `debug` off: the CSRF check trusts the `Host` header it compares the `Origin` with, so name the served hosts; `debug` only lifts the refusal for local development, and then the whole app accepts loopback `Host` names only (`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`; any other `Host` receives `400`) unless `allowed_hosts` names the hosts (see [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md#allowed_hosts)). The in-process test clients are not affected.

## Who may sign in

`Admin()` without `access=` uses its own users:

* A **superuser** holds every permission.
* Other users hold **grants** per model and action: `view`, `add`, `change`, `delete`. A bulk action needs `change`.
* A model without a grant is missing from the sidebar, and its pages answer `404`.
* Grants wrap each model admin's `can`: an override can narrow what a grant allows, never widen it.
* A `JsonValue` column is read-only and shown as JSON text.
* A foreign-key field is read-only when its target has no registered admin or the caller cannot view that target. Posted values for that field are ignored; reference checks also refuse a target they cannot authorize. Creating a row whose such field is required and has no default is refused with a message on the form: register the target, or fill the column in `assign` or `save`.
* An inactive user cannot sign in.

To use your own identity instead (single sign-on, an existing user table), pass an access policy: `Admin(access=Access(auth=..., permissions=[...]))`. The admin then has no sign-in pages and no tables, and your callers' permissions decide what `ModelAdmin.can` allows. See [authentication and access](https://hinoki.caspel.dev/dev/authentication.md).

## The sign-in page

`login` shows a centred card with the site name, the title **Sign in**, a username field, a password field and a full-width button, in the active theme's colours and in its light or dark mode. Every page of the admin redirects there (`303`) when the browser has no valid session.

| Request | Answer |
| --- | --- |
| `POST login`, correct credentials | `303` to the admin root with a new session cookie; any previous session token is closed, never reused |
| `POST login`, wrong username or password, including a username containing NUL | `401` "Wrong username or password." |
| `POST login`, expired or forged form | `403` "The form expired or is invalid. Reload and try again." |
| `POST login`, too many attempts | `429` (see [limit sign-in attempts](https://hinoki.caspel.dev/dev/admin.md#limit-sign-in-attempts)) |
| `GET login` while signed in | `303` to the admin root |
| `POST logout` | `303` to `login`; the session ends and its cookie is cleared |

Usernames are stored in lower case: 1 to 150 letters, digits and `. _ @ + -`, starting with a letter or digit. An unknown username costs the same hashing work as a wrong password and gets the same answer.

`password` changes the signed-in user's password. The form asks for the current password, a new one (at least `admin.min_password_length` characters) and the new one again. A wrong current password, two different new ones or a password that breaks the length rule answer `422` with the reason on the form; an expired form answers `403`. Success ends every other session of the user and redirects (`303`) to the admin root (`?done=password`) with a new session.

### The logo

The sidebar and the sign-in card show a bookmark icon by default. `logo=` replaces it with another built-in icon or with an image you serve yourself:

<!-- doctest: skip reason="fragment: Admin is defined outside this block" -->
```python
Admin(site="Blog Studio", logo="layers")  # a built-in icon
Admin(site="Blog Studio", logo="/static/logo.svg")  # an image from your app
```

An image path must start with a single `/`: the admin's content security policy only allows same-origin images, so an `https://` URL or `//host/...` is refused with a `ValueError` when the `Admin` is built, as is an unknown icon name. The built-in icons are the `i-*` symbols of the admin sprite (`bookmark`, `layers`, `folder`, `users`, `tag`, `image`, ...).

### Sessions and cookies

* The session is a random token in the `hinoki_admin_session` cookie: `HttpOnly`, `SameSite=Lax`, scoped to the admin's path. The database stores only its SHA-256, so a copy of the table cannot be replayed.
* Every form carries a signed CSRF token that must equal the `SameSite=Strict` `hinoki_csrf` cookie. On the sign-in form the token is signed for signing in; on every other form it is bound to the signed-in user. A form is also refused when the browser marks it as sent from another site (`Sec-Fetch-Site: cross-site` or `same-site`) or its `Origin` header names another host; a request without these headers relies on the token alone.
* Cookies are `Secure` on HTTPS. Behind a TLS-terminating proxy, set `server.trusted_proxies` so the forwarded scheme is believed, or pass `Admin(secure_cookies=True)`: cookies are then always `Secure` and named `__Secure-hinoki_admin_session` and `__Secure-hinoki_csrf`, so a sibling site cannot plant them. Changing the option signs everyone out once.
* A session ends after `admin.session_hours`, after `admin.idle_minutes` without a request, on sign-out, on a password change, when the second factor is turned on or off and when its user is deactivated. Reactivating a user never revives an old session.

## Two-factor authentication {#two-factor}

Users can protect their sign-in with a TOTP authenticator app (RFC 6238: HMAC-SHA1, 6 digits, 30-second steps, one step of clock drift either side) and ten single-use recovery codes. The factor belongs to the user's own account; `admin.mfa_required` makes it mandatory.

### Minimal setup

Keys are secrets, so they come from the environment or a `*_FILE` variable (a TOML file cannot hold a `Secret`); the other settings can live in the TOML file the settings class names.

```sh
python -c 'import secrets; print("k1:" + secrets.token_urlsafe(32))'   # prints one key, id k1
export BLOG_ADMIN__MFA_KEYS="k1:..."                                  # paste the printed key
hinoki migrations apply admin                                        # adds the 0004-mfa tables
```

```toml
# settings.toml
[admin]
mfa_required = true          # nobody gets in on a password alone
mfa_pending_minutes = 10     # a password-only sign-in, or a pending setup, lasts this long
mfa_recent_minutes = 15      # turning the factor on or off needs a sign-in this recent
```

Start the app, sign in, and the admin sends you to `/admin/mfa` to set the factor up.

Setup is explicit. Without `admin.mfa_keys` nobody can enrol and a user whose factor is on cannot finish a sign-in with a code (recovery codes still work); `admin.mfa_required = true` without keys is refused when the settings are read.

| Setting | Default | Meaning |
| --- | --- | --- |
| `admin.mfa_keys` | unset | The key ring: one `Secret` or a list shaped `<key id>:<32 random bytes, URL-safe base64>`. The first key encrypts, all of them decrypt |
| `admin.mfa_required` | `false` | A correct password alone never opens the admin; a user without a factor is sent to set one up |
| `admin.mfa_pending_minutes` | `10` | `1` to `60`; how long a sign-in may wait for its code and how long a pending setup lasts |
| `admin.mfa_recent_minutes` | `15` | `1` to `60`; changing the factor needs a sign-in at most this old |

### The flows

* **Enrolment** (**Two-factor authentication** from the password page, or `/admin/mfa`): needs a session signed in within `mfa_recent_minutes` and the password again. It creates a pending secret that expires after `mfa_pending_minutes` and shows the key and the `otpauth://` URI **once**; there is no QR image. With `mfa_required`, a session older than `mfa_recent_minutes` that is sent to setup cannot enrol: the page offers **Sign out**, and signing in again goes straight to enrolment.
* **Confirmation**: a valid code from the app activates the factor in one transaction, shows ten recovery codes **once**, and ends every other session of the user.
* **Sign-in**: a correct password opens only a *pending* sign-in (a cookie that lives `mfa_pending_minutes`). It reaches the code challenge and sign-out, nothing else. A valid code, or a recovery code, swaps it for a full session with a new token.
* **Recovery**: each recovery code works once. Two requests that race with the same code succeed once, on any worker.
* **Revocation**: password plus a current code or a recovery code erases the secret and the codes and ends every session.
* A code already accepted for a time step is refused again, so a code seen over a shoulder cannot be replayed.
* If an operator must reset a user who lost both the device and the codes: `hinoki admin mfa-reset alice`.

### Key rotation

Secrets are encrypted with AES-256-GCM, bound to their user, and stored as `v1.<key id>.<data>`. The first key of `admin.mfa_keys` encrypts; every key decrypts. A secret whose key is not in the ring is never guessed at: the challenge answers `503` and no one is signed in by it (recovery codes do not need the key).

To rotate without a lockout:

```sh
python -c 'import secrets; print("k2:" + secrets.token_urlsafe(32))'   # a new key with a new id
export BLOG_ADMIN__MFA_KEYS="k2:...,k1:..."                          # 1. new key first, old key kept; deploy
hinoki admin mfa-reencrypt                                           # 2. moves every secret to k2
export BLOG_ADMIN__MFA_KEYS="k2:..."                                 # 3. drop k1; deploy
```

`mfa-reencrypt` prints how many secrets it moved. Re-running it is safe from any host, and nothing needs to stop while it runs. Do step 3 only after step 2 has finished.

### Recovery walkthrough

1. **A user loses the phone but kept the recovery codes.** They sign in with the password, follow **Use a recovery code** on the challenge page and enter one (case, spaces and dashes do not matter). It works once. They then open `/admin/mfa`, revoke the factor with the password and a recovery code, and enrol the new device, which issues ten new recovery codes.
2. **A user lost both the device and the codes.** An operator with shell access runs:

    ```sh
    hinoki admin mfa-reset alice     # turns alice's factor off and ends her sessions
    ```

    Alice signs in with her password. With `admin.mfa_required` she is sent straight to enrolment; otherwise she can enrol again from `/admin/mfa`.
3. **A key left the ring too early.** Put it back in `admin.mfa_keys` and run `mfa-reencrypt`; if it is gone for good, `mfa-reset` the affected users.

### Attempt limits

Five attempts per user and scope (challenge, enrolment confirmation, recovery, revoke), then one more each minute, counted in the shared `hinoki_admin_rate_limits` table so every worker agrees, per user rather than per address. When the table cannot be read or written the attempt is refused (`503`), never allowed. A wrong attempt costs budget, so someone who knows a user's password can lock that user's second factor for a few minutes; that is accepted in exchange for bounding guesses.

### Production checklist

* Serve the admin over HTTPS with secure cookies (`Admin(secure_cookies=True)`), and set `server.trusted_proxies` so the forwarded scheme and client address are believed only from your proxy.
* Use one shared database for every worker and host; all second-factor state lives there, none in a process.
* Keep clocks synchronised (NTP). TOTP accepts about 30 seconds of drift either way.
* Keep `admin.mfa_keys` in a secret manager (`*_FILE`), separate from `admin.secret` and from database backups, with the old key until `mfa-reencrypt` has run.
* Before exposing the admin directly to the internet: `admin.mfa_required = true`, HTTPS, allowed hosts, a proxy or firewall limiting who reaches `/admin`, and monitoring of the `503` and `429` answers.
* A custom route, page or action of the admin only ever sees full sessions: a pending sign-in is a separate record that `AdminSessionAuth` does not read, so extra routes cannot accept it.

## Manage users

A superuser sees a **Users** section in the sidebar: create a user, choose the models and actions it may use, rename, deactivate, change a password or delete.

* Only a superuser opens it. No grant does, because a user who could edit users could grant itself everything.
* The permission checkboxes list `view`, `add`, `change` and `delete` for each registered model, then one "open" checkbox for each [custom page](https://hinoki.caspel.dev/dev/admin-customize.md#add-a-page) that has its own grant.
* An empty password on edit keeps the current one. A new one signs the user out everywhere. Passwords are never written back into the page.
* You cannot deactivate yourself, remove your own superuser status or delete yourself. The Users section serializes edits and deletions so an active superuser remains. If two superusers try to demote each other at once, only one demotion can succeed.
* Deleting a user removes its sessions and grants.

`Admin(users=AdminAccounts(), manage_users=False)` leaves the section out, for a site whose users are created another way. `AdminAccounts.set_active(user, False)` deactivates a user from code and ends its sessions. `AdminAccounts(hasher=...)` takes your own password hasher; see [legacy password hashes](https://hinoki.caspel.dev/dev/admin.md#legacy-password-hashes). For external user tables or SSO, pass `Admin(access=..., logout_url=...)` instead of `users=`.

### Legacy password hashes {#legacy-password-hashes}

`AdminAccounts(hasher=...)` takes a `PasswordHasher` (subclass it to keep its bounded thread pool and `HashingBusy` limit). The accounts call it in four ways:

| Call | Used for |
| --- | --- |
| `hasher.hash(password) -> str` | The dummy hash verified for an unknown user, so timing does not say who exists. |
| `await hasher.ahash(password) -> str` | Every new hash (a new user, a password change, an upgrade). |
| `await hasher.averify(password, stored) -> bool` | Sign-in. `PasswordHasher.averify` runs `verify` on the hasher's pool, so overriding `verify` covers both. |
| `hasher.needs_rehash(stored) -> bool` (optional) | After a successful sign-in: when true, the password is hashed again with `ahash` and the row is updated only if it still holds the hash that was verified. If the password was reset meanwhile, the sign-in is refused; if hashing is busy or the write fails, the sign-in still completes (a warning is logged) and the upgrade waits for the next one. |

A user imported from an older system keeps its hash and signs in with the old password; the first sign-in replaces the hash with Argon2id. The built-in `verify` and `needs_rehash` raise `ValueError` for anything that is not an Argon2id string, so a subclass must recognise the old format first:

```python
# myproject/hashers.py
import base64
import hashlib
import hmac

from hinoki.crypto import PasswordHasher

LEGACY = "pbkdf2_sha256$"
MIN_ITERATIONS = 10_000
# The highest count your old system ever wrote: it bounds the work a forged or
# corrupted row can cause at each sign-in.
MAX_ITERATIONS = 2_000_000


def parse_pbkdf2(stored: str) -> tuple[int, bytes, bytes] | None:
    """``(iterations, salt, digest)`` of ``pbkdf2_sha256$<iterations>$<salt>$<base64
    sha256>``, or ``None`` for anything malformed or out of bounds."""
    parts = stored.split("$")
    if len(parts) != 4:
        return None
    _, iterations, salt, expected = parts
    try:
        wanted = base64.b64decode(expected, validate=True)
    except ValueError:  # binascii.Error
        return None
    digits = iterations.isascii() and iterations.isdigit() and len(iterations) <= 9
    rounds = int(iterations) if digits else 0
    sound = MIN_ITERATIONS <= rounds <= MAX_ITERATIONS and bool(salt)
    if not sound or len(wanted) != hashlib.sha256().digest_size:
        return None
    return rounds, salt.encode(), wanted


def verify_pbkdf2(password: str, stored: str) -> bool:
    """A wrong password, never an error, for a malformed or out-of-bounds hash."""
    parsed = parse_pbkdf2(stored)
    if parsed is None:
        return False
    rounds, salt, wanted = parsed
    actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    return hmac.compare_digest(actual, wanted)


class LegacyPasswordHasher(PasswordHasher):
    """Argon2id for every new hash; legacy PBKDF2 hashes still verify and are
    replaced by Argon2id at the user's next sign-in."""

    def verify(self, password: str, stored: str) -> bool:
        if stored.startswith(LEGACY):
            return verify_pbkdf2(password, stored)
        return super().verify(password, stored)

    def needs_rehash(self, stored: str) -> bool:
        return stored.startswith(LEGACY) or super().needs_rehash(stored)
```

<!-- doctest: skip reason="imports myproject, a module of the reader's own project or an optional dependency" -->
```python
from hinoki import admin
from hinoki.admin.users import AdminAccounts
from myproject.hashers import LegacyPasswordHasher

site = admin.Admin(users=AdminAccounts(hasher=LegacyPasswordHasher()))
```

Import the old rows with the hash as stored, for example `AdminUser.acreate(username=..., password_hash="pbkdf2_sha256$600000$...", is_active=True)`.

* The comparison is constant time (`hmac.compare_digest`), and the iteration count is bounded: set `MAX_ITERATIONS` to the most your old system wrote.
* PBKDF2 runs on the hasher's thread pool, because `averify` calls `verify` there.
* The upgrade applies to any verified password, including one shorter than `admin.min_password_length`: the length rule applies when a password is set, not when an accepted one is stored again.
* A rehash replaces `password_hash`, and a session is bound to a digest of it, so the user's *other* open sessions end at the upgrade. The sign-in that triggered it keeps working.
* A PBKDF2 check takes a different time than an Argon2id one, so response time can tell a not-yet-upgraded account from the others. The set shrinks as users sign in; force a password reset for the rest.

## Limit sign-in attempts

The sign-in and password forms pass through a rate limit policy before any password is hashed, and hold no database connection while hashing.

| Policy | Counts in | Behaviour |
| --- | --- | --- |
| `LoginWindow(limit=10, window=60)` (default) | One worker's memory | Each worker counts on its own and forgets on restart: a brake, not a shared limit. Holds at most 10,000 clients and drops the oldest. Serving with more than one worker prints a startup warning to stderr. |
| `DatabaseLoginWindow(limit=10, window=60)` | `hinoki_admin_rate_limits` | One limit for every worker and host, the [`RateLimit`](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action) algorithm: a burst of `limit`, then one attempt every `window / limit` seconds, and a refused attempt costs nothing. Clients are stored as digests. |

```python
# blog/apps/blog/adminsite.py
from hinoki import admin
from hinoki.admin.users import AdminAccounts
from hinoki.admin.users.limits import DatabaseLoginWindow

site = admin.Admin(users=AdminAccounts(login_limit=DatabaseLoginWindow()))
```

Both count per client address and route (a flood on the sign-in never spends the password change's attempts). `DatabaseLoginWindow` is a `RateLimit` subclass, so it keeps its table within a bound, deletes expired rows while counting, and, while the table is full of live ones, counts every new address in one shared window per route, ten times as large. Separately, each user name is delayed after repeated wrong passwords, from any address: past five failures the delay doubles up to five minutes, before any hashing, in the memory of one worker. Unknown names are counted the same.

An IPv6 address counts by its /64. An IPv4-mapped IPv6 address such as `::ffff:203.0.113.1` shares the window for `203.0.113.1`. Requests without a known address share one window ten times as large, so set `server.trusted_proxies` behind a proxy. With `DatabaseLoginWindow`, keep host clocks in sync: each host stamps the windows it opens. Any other policy works too; see [rate limit an action](https://hinoki.caspel.dev/dev/endpoints.md#rate-limit-an-action).

## Serve it under another path

The `Mount` prefix decides where the admin lives; links, assets and the cookie path follow it. `Mount("/ops", site)` serves it at `/ops`. `Admin(prefix="/staff")` adds a path of its own after the mount (`/ops/staff`). An admin included without a `Mount` is served at `/admin`; `Admin(prefix="")` serves it at the root of its mount.

`Admin(trailing_slash=True)` serves every admin page at its path with a trailing slash instead: the sign-in page at `/admin/login/`, the overview at `/admin/`, a list at `/admin/posts/`, a row at `/admin/posts/7/`, and pages and actions you add the same way. Canonical trailing-slash paths answer directly with no redirect. A `GET` (or `HEAD` when enabled) to a slashless admin path such as `/admin` or `/admin/login` answers `308 Permanent Redirect` to the matching trailing-slash URL, preserving query parameters; `POST` to a slashless path answers `405`. This works both standalone and under `Mount("/admin", site)` (a `Mount` prefix itself never ends with `/`). Links, form targets, `Location` headers and `site.url(...)` end with `/`; the stylesheet and other files under `/admin/static/` keep their file paths, and the cookie path stays `/admin`. The option is off by default:

<!-- doctest: skip reason="needs admin.secret in the settings" -->
```python
from hinoki import Hinoki, Mount, admin

site = admin.Admin(site="Blog Studio", trailing_slash=True)
app = Hinoki(include=[Mount("/admin", site)])
```

By default `Admin(implicit_head=None)` inherits implicit `HEAD` from any enclosing `Mount` and from `Hinoki`. When an application sets `Hinoki(implicit_head=False)`, `HEAD /admin/login` answers `405` unless you opt the admin back in; opting the admin in stays scoped to the admin and does not enable implicit `HEAD` for other routes on the app:

<!-- doctest: skip reason="needs admin.secret in the settings" -->
```python
from hinoki import Hinoki, Mount, admin

site = admin.Admin(site="Blog Studio", implicit_head=True)
app = Hinoki(implicit_head=False, include=[Mount("/admin", site)])
```

## Filter a list

`filters` on a `ModelAdmin` declares what staff can filter a list by. Each entry is a column name (the operators follow the column's type) or a `Filter` with the operators you allow. A column of a related model is named `relation__column`:

<!-- doctest: skip reason="fragment: admin is defined outside this block" -->
```python
@site.admin(Post)
class PostAdmin(admin.ModelAdmin[Post]):
    columns = ("title", "published", "created_at", "author__name")
    filters = (
        "published",
        admin.Filter("created_at", ops=("gte", "lte")),
        admin.Filter("author__name", ops=("eq", "contains"), label="Author"),
    )
```

The list shows a form with one input per operator. It is a plain `GET`: `/admin/posts?f.published.eq=true&f.author__name.contains=ada` lists the published posts whose author's name contains `ada`, and the page links, sorting, tabs and search keep those parameters. A blank input is ignored.

* Filters narrow the caller's own scope, the rows `queryset(principal)` returns, and never replace it: a row outside that scope or refused by `can(principal, "view", row)` is not listed or counted, whatever the filter says. A filter that matches nothing the caller may see looks the same as one that matches nothing at all.
* A related column is matched through the admin registered for the related model, under its `queryset`, `can` and `exclude`, as a [related-column search](https://hinoki.caspel.dev/dev/admin-customize.md#show-and-search-a-related-column) is. A caller who may not view that model gets a `403`, and registering the filter without that admin is a `RegistrationError`.
* The total, the page count and the pages come from the rows the caller may view. When `can` is overridden, which rows pass is decided in Python, so the list, the dashboard and sidebar counts read the first 5000 rows of the scope in stable order and count the viewable ones (a count over a larger scope is a lower bound). Put row visibility in `queryset` to keep every count a single SQL query.
* Input is bounded: at most 8 filter values per request, 200 characters each, 20 values for an `in`, and each `field.operator` once. An undeclared field or operator, a value that does not fit the column, or a request past a bound is a `400` that does not repeat the input. Values are escaped wherever the form shows them.
* Filters compare stored values. A column that `display_for` masks, or that holds a secret, should not be declared: `exclude`d and secret columns are refused at registration.

[Operators, types and limits](https://hinoki.caspel.dev/dev/admin-customize.md#filter-the-list-by-column) are listed in the admin reference.

## Errors and edge cases

| When | What fails |
| --- | --- |
| Startup, no `admin.secret` and no `secret=` | `RegistrationError`: "admin: no secret to sign its forms with; set `admin.secret` …" |
| `Admin(access=..., users=...)` | `ValueError`: pass one or the other |
| `register` of `AdminUser`, `AdminSession`, `AdminGrant`, `AdminMfa`, `AdminPendingSession` or `AdminRecoveryCode` (with the admin's own `users=`) | `RegistrationError`: a plain model admin would show password hashes and let a grant holder promote itself |
| `register` with a slug that is taken or reserved (`static`, `search`, `login`, `logout`, `password`, `mfa`) | `RegistrationError` |
| `DatabaseLoginWindow` before `0003-rate-limits` is applied | Sign-in fails with `503 rate_limit_unavailable` on the missing table; apply the migration first |
| One address racing many sign-ins at the same instant | `429` rather than an uncounted attempt |
| A form posting a many-to-many key that is unknown, outside the user's view or too long | The form is shown again with one generic message and nothing is saved ([details](https://hinoki.caspel.dev/dev/admin-customize.md#many-to-many-fields)) |

### Theme tokens and WCAG contrast

Built-in and custom `Theme` objects emit `--hn-*` CSS custom properties from their `light`, `dark`, and `fixed` mappings (see [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)). Alongside the required `COLOR_TOKENS` and `FIXED_TOKENS`, the stylesheet reads these optional tokens with built-in fallbacks:

| Token | Role | Fallback |
| --- | --- | --- |
| `--hn-check` | Checkbox and radio `accent-color` | `var(--hn-accent)` |
| `--hn-font-data` | Monospace font for data cells, counts, badges, and search inputs | inherited `--hn-font` |
| `--hn-drawer-shadow` | Edit drawer elevation shadow | `-8px 0 24px -12px rgba(0,0,0,.12)` |
| `--hn-login-shadow` | Sign-in card elevation shadow | `inset 0 0 0 1px rgb(255 255 255 / .04), 0 16px 36px -16px rgb(0 0 0 / .22)` |
| `--hn-topbar-h` | Sticky top offset for `.hn-drawer` | `4.2rem` (`3.1rem` in `topbar` layout) |

When defining a custom `Theme`, keep text pairs (`text` and `muted` on `bg`/`surface`, `accent-ink` on `accent`, `danger-on` on `danger`) at **4.5:1** or higher (WCAG AA) and non-text UI boundaries (`line-strong`, `focus`, and `check` on `surface`) at **3.0:1** or higher (WCAG 1.4.11). Set `check` explicitly whenever `accent` is a light hue such as yellow on a light surface.

## See also

* [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)
* [`hinoki admin` commands](https://hinoki.caspel.dev/dev/cli.md#admin)
* [Authentication and access](https://hinoki.caspel.dev/dev/authentication.md)
* [Settings](https://hinoki.caspel.dev/dev/settings.md)
