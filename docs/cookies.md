---
status: implemented
related:
  - endpoints.md
  - authentication.md
  - sessions.md
  - settings.md
  - web-security.md
---

# Cookies, redirects and HTML pages

An action that must set or clear a cookie, send the browser elsewhere or answer with a page returns a `Response` built with the helpers below. All of them are in `hinoki.http`, and a bad value raises `ValueError` in the handler (a `500` with a request id), never a corrupted header.

```python
from datetime import UTC, datetime, timedelta

from hinoki import http


@http.get("/auth/login")
async def login() -> http.Redirect:
    return http.Redirect("/auth/done").set_cookie(
        "login_state", "s3cr3t", max_age=600, same_site="Lax"
    )


@http.get("/auth/done")
async def done() -> http.HTML:
    return http.HTML("<!doctype html><p>Signed in.</p>")


@http.post("/auth/logout")
async def logout() -> http.Response:
    return http.Response(204).delete_cookie("bff_token")
```

## Set and delete a cookie

`response.set_cookie(name, value, *, max_age=None, expires=None, path="/", domain=None, secure=True, http_only=True, same_site="Lax")` and `response.delete_cookie(name, *, path="/", domain=None, same_site=None, secure=False)` each return a copy with one more `Set-Cookie` header, so they chain on any `Response`, `Redirect`, `HTML` or `Stream`.

| Argument | Rule |
| --- | --- |
| `name` | An HTTP token: no space, `;`, `,`, `=`, control character or non-ASCII |
| `value` | Cookie-safe: no space, `"`, `,`, `;`, `\` or control character. An empty value is allowed. Encode richer data (base64, percent-encoding) yourself |
| `max_age` | Seconds; `0` or a negative number expires the cookie |
| `expires` | A timezone-aware `datetime` (converted to UTC); a naive one raises `ValueError` |
| `path` | Starts with `/`, no `;` or control character |
| `domain` | Letters, digits, `-` and `.` only; `None` omits the attribute |
| `same_site` | `"Strict"`, `"Lax"`, `"None"` or `None` to omit it; `"None"` requires `secure=True` |

Names starting with `__Secure-` require `secure=True`. Names starting with `__Host-` also require `path="/"` and no domain. `__Http-` and `__Host-Http-` also require `HttpOnly`; deletion includes that attribute. Pass `secure=True` when deleting any protected prefix.

Prefix matching is ASCII case-insensitive. For example, `response.set_cookie("__hOsT-session", "abc", path="/private")` raises `ValueError`. Hinoki preserves the name's original casing in the header.

Calling `set_cookie` twice for the same name keeps both headers and the browser keeps the last. `delete_cookie` writes an empty value, an `Expires` in 1970 and `Max-Age=0`; give it the same `path` and `domain` the cookie was set with, or the browser keeps the original. The session middleware appends its own cookie after the handler and is not affected.

The older function `http.set_cookie(...)`, which returns a header tuple for `Response(headers=[...])`, keeps working; it cannot set `domain` or `expires`.

### Header form

By default the attributes come in Hinoki's order (`Path`, `Domain`, `Expires`, `SameSite`, `Max-Age`, `HttpOnly`, `Secure`) and an empty value is written `name=`. Set `response.cookie_format` to `"django"` to write the form Python's `http.cookies` and Django write, for clients that compare the header text:

```python
from hinoki.settings import AppSettings, CookieFormat, ResponseSettings


class Settings(AppSettings):
    response: ResponseSettings = ResponseSettings(cookie_format=CookieFormat.DJANGO)
```

(or `APP_RESPONSE__COOKIE_FORMAT=django` in the environment, with the prefix your settings class declares.) In this form the attributes are sorted by name (`Domain`, `expires`, `HttpOnly`, `Max-Age`, `Path`, `SameSite`, `Secure`), an empty value is written `""`, and a `max_age` without `expires` also writes `expires` computed from the clock when the response is sent. A deletion reads `bff_token=""; expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/`. The setting applies to every cookie set with these methods, on Kiso and on ASGI servers alike; it does not change cookies written by sessions or the admin. The other `wire` settings change the bytes of JSON answers ([JSON bytes](codecs.md#match-another-stacks-json-bytes)).

## Read the request's cookies

`request.cookies` is a read-only mapping on `Request` and on `MiddlewareRequest` (`request.COOKIES` is the same mapping). A custom `BaseAuth` provider reads `credentials.cookies`, parsed once and on first use ([authentication](authentication.md#custom-multi-credential-providers)):

```python
from hinoki.auth import BaseAuth, Caller, Credentials


class CookieAuth(BaseAuth[str]):
    uses_cookie = True

    def authenticate(self, credentials: Credentials) -> Caller[str] | None:
        token = credentials.cookies.get("bff_token")
        return Caller(id=token, user=token, permissions=frozenset()) if token else None
```

Parsing rules, the same on every server: the header is split at `;`; each part is split at its first `=`, so `d=x=y` gives `x=y`; spaces around a name or value are dropped; one pair of surrounding double quotes is removed (`"x"` gives `x`, a lone quote stays); the first value of a repeated name wins; an empty value is kept; a part without `=` or with an empty name is ignored. There is no percent-decoding and no `\ooo` unescaping. The size of the header is bounded by `execution.max_header_bytes`.

## Redirect

`http.Redirect(url, status=302, *, allow_external=False, headers=())` answers with a `Location` header and no body. `status` is `301`, `302`, `303`, `307` or `308`; any other raises `ValueError`.

By default the target must be a relative reference (`/path`, `path`, `?query`, `#fragment`). A scheme, a host, `//host`, a backslash, a space or a control character (including CR and LF) raises `ValueError`, so a target built from user input cannot send the browser to another site or inject a header. Percent-encode what you put into the URL. Pass `allow_external=True` only for a URL you chose yourself, such as the authorization endpoint of an identity provider: it then accepts `http://`, `https://` and `//host` URLs (still refusing spaces and control characters and any other scheme). A same-host absolute URL needs `allow_external=True` too, because the check has no request to compare against.

<!-- doctest: skip reason="fragment: http is defined outside this block" -->
```python
@http.get("/auth/idp")
async def idp() -> http.Redirect:
    return http.Redirect(authorize_url, 303, allow_external=True)
```

An `atomic=True` action that returns a `Redirect` commits, as for any `Response`.

## HTML

`http.HTML(body, status=200, headers=())` sends `body` (a `str`, encoded as UTF-8) with `Content-Type: text/html; charset=utf-8`. The body is sent as is: escape any user text yourself. There is no template engine in this helper; [email templates](email-templates.md) are a separate, mail-only language.

## OpenAPI and the response check

A handler annotated `-> http.Redirect`, `-> http.HTML` or a union of them is accepted by the response check, which only requires the returned object to be an instance. The OpenAPI document describes `Redirect` as a `3XX` response with a `Location` header and no body, and `HTML` as `text/html` with a string schema; `T | http.Redirect` documents `T` and the `3XX` entry. See [endpoints](endpoints.md#responses).
