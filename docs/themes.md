# Directory themes

A directory theme describes its design tokens and styles in `theme.toml`.
Create a directory such as `themes/ledger` and add this manifest.

    [theme]
    name = "ledger"
    label = "Ledger"
    contract = 1
    extends = "studio"
    css = ["ledger.css"]

    [tokens.light]
    accent = "#0f5132"

Add `themes/ledger/ledger.css`.

    .hn-main {
      color: var(--hn-accent);
    }

Load the directory and pass the theme to a renderer.

    from pathlib import Path

    from hinoki import ui

    theme = ui.Theme.load(Path("themes/ledger"))
    pages = ui.PageRenderer(theme=theme)

## Choose a theme

`ui.PageRenderer(theme=...)` and `Admin(theme=...)` accept a `ui.Theme`,
a built-in name (`studio`, `console`, `paper`, `bento`), the name of an
installed theme, or the path of a theme directory:

    pages = ui.PageRenderer(theme="themes/ledger")
    site = Admin(theme=Path("themes/ledger"))

A string such as `ledger`, made of lowercase letters, digits and `-`,
is a theme name. Write `./ledger` for a directory with that name. An
unknown name is refused when the renderer or admin is created. A path or
an installed name is read when the worker starts (`Hinoki.prepare()`).
A relative path is resolved against the directory of `hinoki.toml`, or
against the current directory when there is none. A theme that cannot be
loaded stops startup with the place it was resolved against:

    RegistrationError: [ui] theme in hinoki.toml: /srv/shop/themes/missing: ... (resolved against /srv/shop, the directory of hinoki.toml)

`[ui] theme` in `hinoki.toml` sets the theme of every renderer and admin
that does not choose one:

    [ui]
    theme = "themes/ledger"

The admin setting `admin.theme` accepts the same values and wins over
`[ui] theme` for the admin; `Admin(theme=...)` wins over both. Without
any of them, `studio` is used.

## Extend a theme

`extends` names the parent and defaults to `"studio"`. A built-in parent
supplies missing tokens and the base stylesheet. With `extends = "none"`,
supply your own CSS and any tokens it uses. The parent can also be an
installed theme or the path of another theme directory, relative to the
child's directory:

    [theme]
    name = "ledger-dark"
    label = "Ledger dark"
    contract = 1
    extends = "../ledger"

The child's tokens and CSS come after its parent's, and its components
win over its parent's. A chain holds at most four directory themes; a
cycle, or one theme name used twice in a chain, is refused. `layout` and
`list_style` need the base stylesheet, so a chain that ends in `"none"`
refuses them.

## Components

A theme can hold `components/Name.html` files written in the
[page template language](templates.md). A file named after a built-in
component (`Document`, `PageHeader`, `AdminShell`, ...) replaces it for
the admin and for ui pages; any other name adds a component that
`ui.use("Name", ...)` places.

    {# themes/ledger/components/PageHeader.html #}
    <header class="lg-head"><h1>{{ title }}</h1></header>

A replacement reads any subset of the values its built-in component
receives, listed in `hinoki.ui.contexts`; a value outside that list is
refused when the worker starts. `{% use parent %}` places the version
below it, the parent theme's or else the built-in one:

    {# themes/ledger/components/Document.html #}
    {% use parent %}
    {{ children }}
    {% section footer %}<footer class="lg-footer">{{ site }}</footer>{% endsection %}
    {% enduse %}

The admin's `AdminShell` and `AdminSidebar` also receive the navigation
as data: `nav_items` holds the overview, the models and the registered
pages, and `extra_items` the extra links. Each item has `href`, `label`,
`icon`, `current`, `count` (the row count, or none) and `group` (the
heading of its page group, or empty). `AdminShell` receives the brand
too (`home`, `logo`, `site` and `user`), so a shell can place the
navigation without the sidebar. A ui page's `UiDocument` passes the
renderer's `site` to `Document`.

    {# themes/ledger/components/AdminShell.html #}
    <nav class="lg-nav" aria-label="Models">
      {% for item in nav_items %}{% use Pill href=item.href label=item.label active=item.current count=item.count /%}{% endfor %}
    </nav>

Theme components hold no `<script>`, event handler attributes or `style`
attributes. The old lowercase admin names (`shell.html`, ...) are refused
with the component name to use. A component is found in this order:

1. the renderer's or admin's own `templates=` directory;
2. the theme, then its parents;
3. the app's templates directory, `[ui] templates`;
4. the built-in components.

## Assets

Files under the theme's `assets/` directory are served beside the
theme's stylesheet. Name them from the CSS or from a token with a
relative URL:

    @font-face {
      font-family: Inter;
      src: url("assets/inter.woff2") format("woff2");
    }

The URL is rewritten to an address with the theme name and a content
token, such as `assets/ledger/inter.woff2?v=3f1c2a`. A ui page serves
it under the renderer's `assets` path (`/_ui/assets/ledger/inter.woff2`),
and the admin under `/admin/static/assets/ledger/inter.woff2`. With the
current token the answer is cached as `immutable`. A parent theme's
assets are served under the parent's name.

Only the files checked when the theme loaded are served, from memory:
a file added later, the manifest, the CSS sources and anything outside
`assets/` answer `404`. An SVG is sent with a sandboxing
`content-security-policy`.

## Installed themes

A package can ship a theme directory and declare it in the
`hinoki.themes` entry-point group:

    [project.entry-points."hinoki.themes"]
    ledger = "ledger_theme"

The value names a top-level package installed as a directory that holds
`theme.toml`. Hinoki locates it without importing it. The entry-point
name must be the theme's `name`. Two distributions installing one name,
a built-in name, a dotted value, or a zipped or namespace package are
refused. Use the name wherever a theme is chosen:

    [ui]
    theme = "ledger"

## Examples

The repository holds two complete themes under
[`examples/themes`](https://github.com/caspel26/hinoki/tree/main/examples/themes):

- `ledger` extends `studio`. It sets tokens, ships the Inter font as an
  asset, adds a `Pill` component, adds a footer to `Document` and
  replaces `AdminShell` with a header navigation and no sidebar.
- `blank` extends `"none"`. One short stylesheet styles the admin and
  ui pages with no base stylesheet; the bulk action bar stays hidden
  through its `hidden` attribute.

Check them and use one in an app:

    hinoki check --theme examples/themes/ledger
    hinoki check --theme examples/themes/blank

    site = Admin(theme=Path("examples/themes/ledger"))

## Limits and checks

The loader rejects symbolic links anywhere in a theme and limits each
stylesheet to 512 KiB and all of a theme's stylesheets to 2 MiB. Each
asset is at most 2 MiB and all of a theme's assets at most 8 MiB.
Stylesheets use UTF-8. CSS imports, escapes and cross-origin URLs are
refused. A relative URL must name a file of the theme's asset inventory.
The asset directory accepts CSS, WOFF, WOFF2, PNG, JPEG, WebP, GIF, ICO,
AVIF and SVG. A theme holds no Python and no JavaScript.

`hinoki check --theme PATH` runs these checks without a project and lists
every problem with its file, line and column
([check](inspect.md#check)). `hinoki theme new NAME --from THEME` writes a
starting copy of a theme and `--blank` a theme that extends nothing
([theme](cli.md#theme)). `hinoki dev` reloads when a file of the configured
theme changes ([serving](serving.md)).
