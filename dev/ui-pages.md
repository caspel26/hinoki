# Build HTML pages from blocks

`hinoki.ui` renders read-only pages from the same blocks the [admin](https://hinoki.caspel.dev/dev/admin-customize.md) uses: sections, tables, record details, stat cards, charts and links. A handler returns a `ui.Page`; a `ui.PageRenderer` turns it into a complete, themed HTML document. There is no template to write and no HTML to escape: every string a block holds is escaped when it is rendered.

```python
# shop/pages.py
import datetime

from hinoki import http, ui

pages = ui.PageRenderer(theme="paper", site="Shop", stylesheets=["/static/app.css"])


@http.get("/orders/{order_id}", renderers=[pages])
async def order(order_id: int) -> ui.Page | http.HTML:
    if order_id > 100:
        return pages.respond(
            ui.Page(ui.Notice("No such order.", "error"), title="Not found"),
            status=404,
        )
    placed = datetime.datetime(2026, 12, 1, 22, 30, tzinfo=datetime.UTC)
    return ui.Page(
        ui.Stats(ui.Stat("Items", 3), ui.Stat("Total", "€ 48.00", tone=ui.Tone.OK)),
        ui.Section(
            "Order",
            ui.Details(
                {
                    "Number": order_id,
                    "Placed": placed,
                    "Status": ui.Badge("Paid", ui.Tone.OK),
                }
            ),
            ui.Table(
                ["Item", "Qty"],
                [["Tea", 2], [ui.Link("Mug", "/items/mug"), 1]],
                caption="Lines",
            ),
        ),
        ui.Text("Thank you."),
        ui.Link("All orders", "/orders"),
        title=f"Order {order_id}",
        subtitle="Placed this week",
    )
```

<!-- doctest: skip reason="imports shop, a module of the reader's own project or an optional dependency" -->
```python
# shop/main.py
from hinoki import Hinoki

from shop.pages import order, pages

app = Hinoki(include=[pages, order])
```

`GET /orders/7` answers `200 text/html; charset=utf-8`. The renderer is **included in the application** next to the route (`include=[pages, order]`, or in the project's `routes` list), because it serves its own stylesheet.

## Blocks

A page holds these blocks. They are the classes the admin uses (`admin.Table is ui.Table`), so one set of reference and one look.

| Block | What it shows |
| --- | --- |
| `ui.Text(text)` | a paragraph |
| `ui.Notice(text, kind)` | a message box; `kind` is `"info"`, `"ok"` or `"error"` |
| `ui.Section(title, *blocks)` | a titled card holding other blocks; sections do not nest |
| `ui.Table(columns, rows, empty=, caption=)` | a read-only table; a cell is text, a number, a date, `None`, a `ui.Badge`, `ui.Avatar`, `ui.Link` or a [component](https://hinoki.caspel.dev/dev/ui-components.md) |
| `ui.Details(fields)` | a record's labelled values, one per line; a value is any table cell |
| `ui.Stats(*stats)` | a row of `ui.Stat(label, value, icon=, tone=, series=, href=)` cards |
| `ui.Chart(kind, labels, series)` | a bar or line chart drawn as SVG on the server, with its numbers in a table ([charts](https://hinoki.caspel.dev/dev/admin-customize.md#charts)) |
| `ui.Link(label, href)` | a link as a block of its own, in a section, or in a cell. Same-site paths, `http(s)`, `mailto:` and `tel:` render as `<a>`; other schemes are shown as plain text |
| a [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md) | your own block, from a checked template |
| `ui.use("Name", **values)` | a [template-only component](https://hinoki.caspel.dev/dev/templates.md), a file `components/Name.html` |

`Text`, `Notice`, `Table`, `Details`, `Stats`, `Section` and `Link` also accept keyword-only `css_class=` (space-separated CSS class tokens) and `attrs=` (a mapping of safe HTML attributes: `id`, `role`, `title`, `lang`, `dir`, `tabindex`, `data-*` and `aria-*`; event handlers and `style` are refused). When a key in `attrs` matches a default attribute on the block's root element (such as `role` on `Notice`, or `tabindex`, `role`, and `aria-label` on `Table`), the value in `attrs` overrides the default. `ui.Page` and `ui.Section` skip `None` and `False` entries in `*blocks`, so conditional expressions such as `retry and ui.Link("Try again", "/")` work inline.

In page templates (`components/Name.html`), `{% if val is none %}` and `{% if val is not none %}` test explicitly for `None`, so falsy values such as `0` or `""` are preserved instead of being treated as empty. Both forms guard non-`None` branches for parameter inference.

`ui.Badge`, `ui.Avatar` and `ui.Tone` are cell values and colours; `ui.Stat` goes inside `ui.Stats`. Text, numbers, dates and `None` in a cell or a detail value are escaped as text; a `datetime` is shown as `YYYY-MM-DD HH:MM` in the application's timezone (`timezone` in the [settings](https://hinoki.caspel.dev/dev/utilities.md#application-timezone)); the page above shows `2026-12-01 23:30` for 22:30 UTC under `Europe/Rome`. `Raw` is not special in a cell: it is escaped like any text.

The `UiDocument` component uses the shared `Document` skeleton for the page head, skip link and surrounding HTML. It provides the main content area, page stylesheets and scripts. The admin uses the same skeleton and supplies its script as a rendered block. The sign-in page also has a keyboard skip link that focuses the form's main region.

## `ui.Page`

<!-- doctest: skip reason="fragment: ui is defined outside this block" -->
```python
ui.Page(
    *blocks,
    title,
    subtitle="",
    head_title=None,
    heading=True,
    body_class="",
    stylesheets=(),
    scripts=(),
    inline_scripts=(),
)
```

* `title` is required: it is the `<title>` (followed by the renderer's `site`) and the page's `<h1>`. An empty one is a `ValueError` (`a ui.Page needs a title`).
* `head_title` overrides `<title>` independently of the visible `<h1>`; set `heading=False` to omit the `<h1>` element while keeping `<title>`.
* `body_class` adds space-separated CSS classes to `<body>`.
* `stylesheets` and `scripts` are same-origin paths added after the renderer's own; a script is loaded with `defer`. Anything that is not a path on this origin, such as `https://cdn.example/x.css`, `//host/x.js` or `x.css`, is a `ValueError` when the `Page` or the renderer is built:

```text
ValueError: stylesheets: 'https://cdn.example/x.css' is not a same-origin path such as '/static/app.css' (the page's CSP only allows its own origin)
```

* `inline_scripts` is an opt-in sequence of inline JavaScript strings rendered as `<script nonce="...">...</script>` at the end of `<body>`. Each `Page` with `inline_scripts` gets a fresh per-page cryptographic nonce, and the renderer adds `script-src 'self' 'nonce-<nonce>'` to that response's `Content-Security-Policy` header automatically. Strings containing `</script` or `<!--` are refused with `ValueError`.
* A `Form`, an `ActionButton` or an `ActionForm`, anywhere in the page (also in a section, a cell or a detail value), is a `TypeError` when the page is built, because a ui page is read-only:

```text
TypeError: a ui.Page cannot hold ActionButton: it is an admin block; ui pages are read-only
```

## `ui.PageRenderer`

<!-- doctest: skip reason="signature sketch, not code" -->
```python
ui.PageRenderer(
    *,
    assets="/_ui",
    theme=None,
    site="",
    stylesheets=(),
    scripts=(),
    lang="en",
    templates=None,
    icons=None,
    minimal=False,
    check_uses=(),
)
```

| Option | Meaning |
| --- | --- |
| `theme` | a built-in name (`studio`, `console`, `paper`, `bento`), a [`ui.Theme`](https://hinoki.caspel.dev/dev/admin-customize.md#choose-or-build-a-theme), the name of an [installed theme](https://hinoki.caspel.dev/dev/themes.md#installed-themes) or the path of a [theme directory](https://hinoki.caspel.dev/dev/themes.md); unset, `[ui] theme` in `hinoki.toml`, else `studio`. A path or installed name is read when the application starts. Light and dark follow the system preference through CSS, with no script; only the theme's tokens apply, not its admin layout |
| `site` | appended to every `<title>`: `Order 7 · Shop` |
| `stylesheets`, `scripts` | same-origin paths on every page |
| `assets` | the path under which the theme's stylesheet and [assets](https://hinoki.caspel.dev/dev/themes.md#assets) are served, `/_ui` by default; each renderer has its own; a literal path such as `/_ui` or `/assets/ui` |
| `lang` | the `lang` of the document |
| `templates` | a directory of [template-only components](https://hinoki.caspel.dev/dev/templates.md), `components/Name.html`, for this renderer only; they win over the app's templates directory (`[ui] templates` in `hinoki.toml`). A relative path is resolved against the current directory when the renderer starts |
| `icons` | SVG icon sprite mode: `"all"` (default) embeds the full sprite, `"used"` embeds only `<symbol>` elements referenced by the rendered page (none if no icons are used), `"none"` omits the sprite |
| `minimal` | when `True`, omits the built-in theme stylesheet `<link>` and defaults `icons` to `"used"` for lean standalone pages |
| `check_uses` | modules, functions or Python source paths whose literal `ui.use(...)` calls are checked against this renderer's templates at startup (`prepare()` and `reload()`). You can also call `ui.check_uses(target, renderer)` directly in tests |

Use the renderer as the `renderers=[...]` of a route whose handler returns a `ui.Page`. Returning anything else is a `TypeError`, so a `500` (`ui.PageRenderer renders a ui.Page, not str`). Nothing is read when the renderer is created; it reads its templates (its `templates=` directory, the app's templates directory and the built-in components) and builds its stylesheet when the application starts.

### Fragments and reloading templates

Use `pages.fragment(*blocks)` to render one or more blocks as an HTML fragment without the `<!doctype html>` wrapper, or `pages.respond_fragment(*blocks, status=200)` to return an `http.HTML` response with the renderer's `Content-Security-Policy` and `Cache-Control: no-store` headers. Call `pages.reload()` to re-read and re-compile templates from disk in-process (keeping the previous prepared templates intact if a template has an error).

<!-- doctest: skip reason="fragment: ui is imported outside this block" -->

```python
pages = ui.PageRenderer(minimal=True, stylesheets=["/static/standalone.css"])


@http.get("/callback", renderers=[pages])
async def callback() -> ui.Page:
    return ui.Page(
        ui.Notice("Signed in.", "ok", css_class="card"),
        ui.Link("Contact support", "mailto:support@example.com"),
        title="Signed in",
        head_title="Callback",
        heading=False,
        body_class="standalone",
        inline_scripts=['window.location.replace("/app");'],
    )
```

### The stylesheet route

Including the renderer adds one hidden, public route, `GET /_ui/{*path}`, that serves the theme's stylesheet, `/_ui/{theme}.css`, and its [assets](https://hinoki.caspel.dev/dev/themes.md#assets), `/_ui/assets/{theme}/{file}`; any other path answers `404`. Each page links it with a version, `/_ui/paper.css?v=901eaf7935`, answered with `cache-control: public, max-age=31536000, immutable` when `v` is the current version and `no-cache` otherwise. Under `Mount("/support", [pages, order])` the route and the link move under `/support`; one renderer object is included under one mount only (`use one renderer per mount`). The route stays out of the OpenAPI document and of application MCP; the page routes stay in them, as `text/html` with an empty schema (add `include_in_schema=False` to hide one).

A route that renders with a renderer the application does not include stops startup:

```text
RegistrationError: p uses a ui.PageRenderer that this application does not include; add it to include=[...]
```

Use one renderer per look, each with its own `assets`. Two renderers with the same `assets` serve the same path and the second include is refused (`two ui.PageRenderer serve /_ui; give each renderer its own assets=`). A renderer shared by applications with different timezones is refused too.

### Headers

Every page it renders carries:

* `content-security-policy: default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'`
* `cache-control: no-store`

The framework's own `x-content-type-options`, `x-frame-options` and `referrer-policy` apply as on every route. A page holds no inline script or style, so the policy blocks nothing the page needs; your own stylesheets and scripts must be files on this origin, for example from [`http.Static`](https://hinoki.caspel.dev/dev/static-files.md). The same rule governs [components](https://hinoki.caspel.dev/dev/ui-components.md#under-the-content-security-policy).

These headers come from `Renderer.response_headers(value)`, a method every renderer has. It returns the headers added to a successful answer the renderer wrote and is empty by default; see the [reference](https://hinoki.caspel.dev/dev/reference/codecs.md).

### Another status

A route's `status=` applies as usual. To answer one page with another status, return `pages.respond(page, status=...)`, which gives an `http.HTML` with the same headers, and annotate the route `-> ui.Page | http.HTML`, as `order` does for the `404` above. `respond` takes a `ui.Page` only.

### Errors stay JSON

An error raised in the handler, or before it, is the application's JSON answer, not a page:

```console
$ curl -si localhost:8000/orders/abc
HTTP/1.1 422 Unprocessable Entity
content-type: application/json
...
{"error":"validation_error", ... "details":[{"path":"order_id","code":"type","message":"invalid value"}]}
```

An unknown URL is the usual JSON `404`. Answer the cases a page should show yourself with `respond(page, status=...)`.

### Read-only

A ui page shows data; it has no forms, no `POST` and no CSRF handling. Use the [admin](https://hinoki.caspel.dev/dev/admin-customize.md) for pages that change data.

## Share blocks with the admin

A function that builds blocks serves both: `ui.Section`, `ui.Table`, `ui.Details` and the other blocks are the very classes `hinoki.admin` exports, and a [component](https://hinoki.caspel.dev/dev/ui-components.md) renders in an admin page, a table cell and a ui page alike. Only `Form`, `ActionButton` and `ActionForm` are the admin's own. Build a "block function" once and call it from an admin page handler and from a ui route; see [reuse blocks across pages](https://hinoki.caspel.dev/dev/admin-customize.md#reuse-blocks-across-pages).

## See also

* [Page templates and components](https://hinoki.caspel.dev/dev/templates.md)
* [Build components](https://hinoki.caspel.dev/dev/ui-components.md)
* [Serve static files](https://hinoki.caspel.dev/dev/static-files.md)
* [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)
* [Cookies, redirects and HTML pages](https://hinoki.caspel.dev/dev/cookies.md)
