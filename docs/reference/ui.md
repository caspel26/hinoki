---
description: API reference for hinoki.ui, the read-only blocks, pages and components.
---

# UI pages and components API

`from hinoki import ui`. Guides: [build HTML pages from blocks](../ui-pages.md), [build your own components](../ui-components.md). The blocks are shared with the [admin](admin.md): `admin.Table is ui.Table`.

## Pages

::: hinoki.ui.Page
    options:
      show_if_no_docstring: true

::: hinoki.ui.PageRenderer
    options:
      show_if_no_docstring: true

`PageRenderer.response_headers(value)` returns the `Content-Security-Policy` and `Cache-Control: no-store` headers that are added to every page it renders. It overrides [`Renderer.response_headers`](codecs.md), which adds none.

## Components

::: hinoki.ui.Component
    options:
      show_if_no_docstring: true

::: hinoki.ui.Template
    options:
      show_if_no_docstring: true

::: hinoki.ui.TemplateError

::: hinoki.ui.fields

::: hinoki.ui.use

::: hinoki.ui.check_uses

::: hinoki.ui.Use
    options:
      show_if_no_docstring: true

## Blocks

::: hinoki.ui.Block

::: hinoki.ui.Section

::: hinoki.ui.Text

::: hinoki.ui.Notice

::: hinoki.ui.Table

::: hinoki.ui.Details

::: hinoki.ui.Stats

::: hinoki.ui.Chart

::: hinoki.ui.Link

## Values in blocks

::: hinoki.ui.Badge

::: hinoki.ui.Avatar

::: hinoki.ui.Stat

::: hinoki.ui.Tone

## Themes

::: hinoki.ui.Theme

::: hinoki.ui.THEMES
