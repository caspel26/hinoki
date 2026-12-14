---
description: API reference for request parsers and response renderers.
---

# Parsers and renderers

::: hinoki.parsers.Parser

::: hinoki.parsers.JSONParser

::: hinoki.parsers.FormParser

::: hinoki.parsers.MultiPartParser

::: hinoki.parsers.TextParser

::: hinoki.parsers.BytesParser

::: hinoki.parsers.XMLParser

::: hinoki.parsers.Parsed

::: hinoki.errors.InvalidBody

::: hinoki.http.UploadedFile

A renderer may also add headers to the successful answer it wrote: override `Renderer.response_headers(value)`, which receives the value the handler returned and returns `(name, value)` pairs; the default adds none. [`ui.PageRenderer`](ui.md#hinoki.ui.PageRenderer) uses it to send its `Content-Security-Policy` and `Cache-Control: no-store`.

::: hinoki.renderers.Renderer
    options:
      show_if_no_docstring: true

::: hinoki.renderers.JSONRenderer

::: hinoki.renderers.HTMLRenderer

::: hinoki.renderers.TextRenderer

::: hinoki.renderers.BytesRenderer

::: hinoki.renderers.RedirectRenderer

::: hinoki.renderers.XMLRenderer
