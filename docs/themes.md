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

The `extends` field defaults to `"studio"`. A built-in parent supplies
missing tokens and the base stylesheet. With `extends = "none"`, supply
your own CSS and any tokens it uses. `layout` and `list_style` select
structures in the base stylesheet, so this manifest has neither option.

The loader rejects symbolic links and limits each stylesheet to 512 KiB
and all of a theme's stylesheets to 2 MiB. Stylesheets use UTF-8. CSS
imports, escapes and cross-origin URLs are refused. Each `assets/...`
reference must identify a file in the theme's asset inventory. The asset
directory accepts CSS, WOFF, WOFF2, PNG, JPEG, WebP, GIF, ICO, AVIF and SVG.
