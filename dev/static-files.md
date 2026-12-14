# Serve static files

`http.Static` serves the files of a directory under a URL prefix: stylesheets, scripts, images, fonts or the build of a frontend. It answers `GET` and `HEAD` only, never lists a directory and never follows a request path into the file system.

<!-- doctest: skip reason="uses __file__, which the example runner does not point at a project" -->
```python
# portal/main.py
from pathlib import Path

from hinoki import Hinoki, http

static = http.Static("/static", Path(__file__).parent / "static")


@http.get("/")
def home() -> http.HTML:
    return http.HTML(
        f'<link rel="stylesheet" href="{static.url("app.css")}"><h1>Hello</h1>'
    )


app = Hinoki(include=[static, home])
```

With `portal/static/app.css` on disk, the page links `/static/app.css?v=18f042fdadc42fcc-13` and the file answers:

```console
$ curl -si localhost:8000/static/app.css   # some headers left out
HTTP/1.1 200 OK
content-type: text/css; charset=utf-8
etag: W/"18f042fdadc42fcc-13"
last-modified: Fri, 11 Dec 2026 17:25:08 GMT
cache-control: no-cache
accept-ranges: none
x-content-type-options: nosniff
content-length: 19

body { margin: 0 }
```

A `Static` is an ordinary route (`GET {prefix}/{*path}`, with `HEAD`), so the host check, CORS, the security headers, the request id and `access=` apply as they do for any action. It is hidden from the OpenAPI document and from `llms.txt`, and application MCP never exposes it.

## Declare a mount

<!-- doctest: skip reason="signature sketch, not code" -->
```python
http.Static(prefix, directory, *, access=None)
```

* `prefix` is a literal ASCII path that starts with `/` and does not end with one, such as `/static` or `/assets/v2`. `/` is refused: serving a whole site from the root is the [single-page app](https://hinoki.caspel.dev/dev/static-files.md#serve-a-single-page-app) question. A prefix with `{`, `}`, `*`, `%`, `?`, `#`, `\`, whitespace or `//` is a `ValueError`.
* `directory` is absolute or relative to the working directory, so build it from `Path(__file__).parent` as above. Nothing is read when the `Static` is created.
* `access` is an [`Access` policy](https://hinoki.caspel.dev/dev/authentication.md); `None` makes the mount public.

The prefix belongs to the mount. Any other route that is the prefix itself or lies below it is a `RegistrationError`, whichever is included first:

```text
RegistrationError main.<locals>.extra: /static/extra is inside the http.Static mount at /static; that prefix belongs to the mount
```

Two mounts at one prefix are refused too (`the http.Static prefix /static is declared twice ...; declare each prefix once`). Mount a `Static` inside a `Mount("/v1", ...)` to place it under that prefix; a `Mount` whose path has a parameter is refused.

### In `hinoki.toml`

A public mount can be declared in the manifest. `directory` is relative to the directory of `hinoki.toml`, not to the working directory, and an absolute path is kept:

```toml
# hinoki.toml
[project]
application = "portal.main:app"
routes = "portal.routes:routes"

[[static]]
path = "/static"
directory = "portal/static"
```

`Hinoki()` adds each `[[static]]` mount to the routes it loads from `[project] routes`. Like `routes`, the manifest mounts are used only when `include=` is left out; with an explicit `include=` (even `include=[]`) pass them by hand:

<!-- doctest: skip reason="needs a hinoki.toml project" -->
```python
from hinoki import Hinoki
from hinoki.project import manifest_static

app = Hinoki(include=[*manifest_static(), *my_routes])
```

A `[[static]]` table has exactly the keys `path` and `directory`, and each `path` appears once. A mount that needs `access=` is declared in Python, because the manifest refuses it:

```text
ProjectError [[static]] mounts are public; declare a protected mount in Python with http.Static("/prefix", directory, access=...)
```

## Link to a file

`static.url(name)` returns the mounted URL of a served file with a version token: `/static/app.css?v=18f042fdadc42fcc-13`. Under `Mount("/assets", static)` the same call returns `/assets/static/app.css?v=...`. Names use `/` and are percent-encoded. The token is read when the application starts; the call raises:

* `RuntimeError` before the application has started (`http.Static('/a', '.') has not started: its files are read when the application starts`), so call it from a handler or after startup, not at import;
* `LookupError` for a name the mount does not serve (`http.Static('/x', '...') serves no file named 'nope.css'`).

The page-level helpers take plain paths for the same reason: `ui.PageRenderer(stylesheets=["/static/app.css"])` is built at import, when `url()` is not yet available. A plain path is revalidated on every visit; see below.

## Caching

Every `200` carries a weak `ETag` and a `Last-Modified` date derived from the file's modification time and size, plus `accept-ranges: none`.

| Request | `cache-control`, public mount | `cache-control`, mount with `access=` |
| --- | --- | --- |
| `?v=` equal to the file's current token (what `url()` returns) | `public, max-age=31536000, immutable` | `private, max-age=31536000, immutable` |
| no `v`, or a `v` that no longer matches | `no-cache` | `private, no-cache` |

A browser may therefore keep a versioned URL for a year without asking, and a file edited after the page was built (so the page still names the old token) is revalidated and never served stale. A [protected mount](https://hinoki.caspel.dev/dev/static-files.md#protect-a-mount) answers one caller, so its answers are `private`: a shared cache (a CDN or a proxy) does not keep them. A `304` carries the same `cache-control` as the `200` would.

Conditional requests follow RFC 9110 for `GET` and `HEAD`:

* `If-None-Match` decides when present. It takes a list, `*` and weak comparison. A match answers `304` with `etag`, `last-modified` and `cache-control`, and no body.
* `If-Modified-Since` is read only without `If-None-Match`, and only in the `IMF-fixdate` form (`Sun, 06 Nov 1994 08:49:37 GMT`). Any other date is ignored and the file is sent.

```console
$ curl -si -H 'If-None-Match: W/"18f042fdadc42fcc-13"' localhost:8000/static/app.css
HTTP/1.1 304 Not Modified
etag: W/"18f042fdadc42fcc-13"
last-modified: Fri, 11 Dec 2026 17:25:08 GMT
cache-control: no-cache
```

`Range` is not supported: a request with `Range` gets the whole file with `200`. The `ETag` is weak because [Kiso can compress](https://hinoki.caspel.dev/dev/compression.md) the body.

## Content types

The type comes from the extension, matched without case, from a fixed table. An extension that is not in it is sent as `application/octet-stream`. The `text/` types and `text/javascript` carry `charset=utf-8`; `application/xml` and the JSON types carry none, so an XML file declares its encoding in its own `<?xml ... ?>` line (UTF-8 when it has none).

| Extension | Type |
| --- | --- |
| `css` | `text/css` |
| `js`, `mjs` | `text/javascript` |
| `json`, `map` | `application/json` |
| `webmanifest` | `application/manifest+json` |
| `html`, `htm` | `text/html` |
| `txt` | `text/plain` |
| `csv` | `text/csv` |
| `xml` | `application/xml` |
| `svg` | `image/svg+xml` |
| `png`, `jpg`, `jpeg`, `gif`, `webp`, `avif` | `image/png`, `image/jpeg`, `image/gif`, `image/webp`, `image/avif` |
| `ico` | `image/vnd.microsoft.icon` |
| `woff`, `woff2`, `ttf`, `otf` | `font/woff`, `font/woff2`, `font/ttf`, `font/otf` |
| `wasm` | `application/wasm` |
| `pdf` | `application/pdf` |
| `mp4`, `webm`, `mp3` | `video/mp4`, `video/webm`, `audio/mpeg` |

Every route already sends `x-content-type-options: nosniff`, so a browser does not second-guess these types.

## What is served

The files are listed once, when each worker starts: Hinoki walks the directory and a request is an exact lookup in that list. No request path ever reaches the file system, so `..`, `%2e%2e`, `%2f`, a backslash, a NUL byte, `//` and case tricks find nothing (`404`). The URL `/static/APP.CSS` does not serve `app.css`.

Left out of the list, and so answered `404` like any unknown name:

* every name that starts with `.` at any depth, `.env` and `.git/` included, whatever the case;
* a symlinked directory (it is not entered), and a symlink to a file whose real path is outside the directory or passes through a dotfile;
* names a URL cannot carry the same way on every platform: names that are not UTF-8, names with control characters or one of `\ : * ? " < > |`, names ending in a dot or a space, and the Windows device names `CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9` and `LPT1`-`LPT9` with any extension;
* the directory itself: `/static`, `/static/` and `/static/sub/` are `404`. There is no listing and no `index.html` for a directory.

Other answers: a method other than `GET` or `HEAD` is `405` with `allow: GET, HEAD`; a path that is not valid percent-encoding is `400` `bad_path_encoding`; a decoded path longer than 4,096 bytes is `404`.

Adding a file needs a restart: the list is read at startup, like the admin's `admin.css`. A file that is edited or replaced afterwards is served as it is then, with its new `ETag`; one that is deleted answers `404`. A file or a directory on the way to it that is replaced by a symlink after startup is not followed and answers `404`: on Unix each file is opened from the served directory down, one name at a time, without following a link, and the Python lane checks the real path against the directory again before it sends the file.

## Keep the directory yours

**Point `Static` only at a directory that no one but the deployer can write to.** An HTML or SVG file served from the application's own origin can run script with the application's cookies, so a directory that holds user uploads is a stored-XSS hole. Uploads belong in [`hinoki.storage`](https://hinoki.caspel.dev/dev/storage.md), not in a served directory.

Two facts limit the damage of a mistake, and neither replaces the rule. An `.svg` and an `.xml` file, which can both run script when they are opened directly, are sent with `content-security-policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox`. An `.html` file is served as `text/html` with no policy of its own, because a built frontend needs its scripts: it runs with the application's origin, which is why the directory must stay yours.

## Protect a mount

<!-- doctest: skip reason="uses __file__, which the example runner does not point at a project" -->
```python
# portal/reports.py
from pathlib import Path

from hinoki import Access, Caller, http
from hinoki.auth import BearerAuth


class Staff(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        if token == "staff-token":  # look the token up in your own store
            return Caller(id="u1", user="ada", permissions=frozenset({"reports:read"}))
        return None


reports = http.Static(
    "/reports",
    Path(__file__).parent / "reports",
    access=Access(auth=Staff(), permissions=["reports:read"]),
)
```

An anonymous request is `401` and a caller without the permission is `403`, exactly as for any action. A mount with `access=` is reported by `hinoki routes --lanes` on the Python lane with the reason `static_access`.

## Which lane answers

On [Kiso](https://hinoki.caspel.dev/dev/kiso.md) a public mount can be answered without Python. The server matches the route, looks the file up in the list, opens it, evaluates the conditional headers and sends the file itself, so the bytes never enter Python. `hinoki routes --lanes` shows such a mount as `native: native_static`.

The native lane is used only when the mount is public, no middleware applies to it (application middleware counts), it has no rate limit and the application has no custom `error_formatter`. Otherwise Python runs the route (`access=`, middleware, the formatter) and one native call looks the file up and answers the conditional request; Kiso still sends the bytes. The host policy, the HTTPS redirect, CORS and the security headers apply on both lanes.

Under Granian or another ASGI server the Python route runs and the file is sent as an [`http.File`](https://hinoki.caspel.dev/dev/streaming.md) answer: with the ASGI `http.response.pathsend` extension when the server offers it, otherwise in chunks on the bounded sync executor. No file is read whole into memory, so there is no size limit.

`hinoki doctor` counts a public mount among the native routes. With [compression](https://hinoki.caspel.dev/dev/compression.md) on and `compression.files` set, a file is compressed like any other file body: the `ETag` stays weak and `content-length` is dropped.

## Limits

| Limit | Value | When it is exceeded |
| --- | --- | --- |
| Files in one mount | 20,000 | startup stops with a `RegistrationError` naming the mount: `http.Static('/many', '...'): the directory holds more than 20000 files` |
| Decoded request path | 4,096 bytes | `404` |
| Files opened at once, in the whole process | 64 | `503` `overloaded` with `retry-after` |

A directory that does not exist, a path that is not a directory, and `/` stop startup with a `RegistrationError` that names the mount and says why (`http.Static('/f', '...'): the directory does not exist`, `the path is not a directory`, `the file system root cannot be served`). An empty directory starts and answers `404` for every name.

## WSGI is refused

`WSGIAdapter` collects whole answers and refuses every streamed one, and a mount is one. Starting an application with a `Static` under it stops with `WSGIStartupError`:

```text
WSGIAdapter cannot serve streamed responses (Stream, EventStream, File); serve with ASGI or Kiso: http.Static at /static
```

## Serve a single-page app

`http.Static` has no `index.html` and no fallback route, so a frontend's entry point is a route you write. Mount the build's asset directory and answer the page with [`http.File`](https://hinoki.caspel.dev/dev/streaming.md):

<!-- doctest: skip reason="uses __file__, which the example runner does not point at a project" -->
```python
# portal/main.py
from pathlib import Path

from hinoki import Hinoki, http

DIST = Path(__file__).parent / "dist"
assets = http.Static("/assets", DIST / "assets")


@http.get("/app")
def index() -> http.File:
    return http.File(DIST / "index.html", root=DIST)


app = Hinoki(include=[assets, index])
```

`/app` returns the page and `/assets/main.js` the script with `text/javascript`. Add one such route for each client-side path the frontend uses.

## See also

* [Stream a response](https://hinoki.caspel.dev/dev/streaming.md)
* [Kiso server](https://hinoki.caspel.dev/dev/kiso.md)
* [Hosts, CORS and HTTPS](https://hinoki.caspel.dev/dev/web-security.md)
* [Build HTML pages from blocks](https://hinoki.caspel.dev/dev/ui-pages.md)
* [Core API reference](https://hinoki.caspel.dev/dev/reference/web.md#static-files)
