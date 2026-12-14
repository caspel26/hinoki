# Build your own components

A `ui.Component` is a block you define: a [`Schema`](https://hinoki.caspel.dev/dev/schemas.md) whose fields are the values and whose `template` is a small piece of HTML with placeholders. Like any `Schema`, it is built with keyword arguments, frozen, and validated when it is built. A component goes anywhere a built-in block does: on a [ui page](https://hinoki.caspel.dev/dev/ui-pages.md), inside a `Section`, in a table cell or a detail value, and on an [admin page](https://hinoki.caspel.dev/dev/admin-customize.md#use-components-in-admin-pages).

There is no logic in a template. It has placeholders and nothing else, and Hinoki checks it when the application starts: every place where escaping cannot protect a value is refused with a message that names the class, the line and the column. That check is why a component is safe to feed with request data.

```python
# shop/components.py
from hinoki import ui


class Progress(ui.Component):
    template = (
        '<p class="progress">{{ label }}: '
        '<meter value="{{ value }}" max="100">{{ value }}%</meter></p>'
    )
    label: str
    value: int


class Card(ui.Component):
    template = "templates/card.html"
    title: str
    url: str
    body: ui.Children = ()
```

```html
<!-- shop/templates/card.html -->
<article class="card">
  <h3><a href="{{ url }}">{{ title }}</a></h3>
  {{ body }}
</article>
```

<!-- doctest: skip reason="fragment: ui is defined outside this block" -->
```python
# in a handler that returns a ui.Page
ui.Page(
    Card(
        title="Packing",
        url=f"/orders/{order_id}/label",
        body=[Progress(label="Packed", value=60)],
    ),
    title=f"Order {order_id}",
)
```

renders

```html
<article class="card">
  <h3><a href="/orders/7/label">Packing</a></h3>
  <p class="progress">Packed: <meter value="60" max="100">60%</meter></p>
</article>
```

## Fields and placeholders

Assign `template` as a class attribute without an annotation. Use inline text, a relative file name ending in `.html` such as `"templates/card.html"`, or `ui.Template.file(absolute_path)`. Hinoki resolves a relative file name from the module that assigns it. It reads the file when the component is loaded, and the file must be at most 64 KiB of UTF-8.

A class template can branch on its field values, for example:

<!-- doctest: skip reason="fragment: ui is defined outside this block" -->
```python
class Status(ui.Component):
    template = (
        "{% if ready %}<strong>{{ label }}</strong>"
        "{% else %}<em>{{ label }}</em>{% endif %}"
    )
    ready: bool
    label: str
```

The `if` reads the Boolean field directly, and the renderer escapes `label`
in either branch. In a template that uses page syntax, `{{ body }}`
places a block field in text. Hinoki refuses a block placement inside an
attribute when it loads the component. See [page templates](https://hinoki.caspel.dev/dev/templates.md)
for conditional syntax.

When a class omits `template`, its renderer can supply a file named after
the class. For example, put `<b>{{ label }}</b>` in
`templates/components/LedgerValue.html` and use this component with
`ui.PageRenderer(templates="templates")`:

<!-- doctest: skip reason="fragment: ui is defined outside this block" -->
```python
class LedgerValue(ui.Component):
    label: str
```

`LedgerValue(label="Balance")` validates the field in Python and the renderer
places it using the file. For a module-level component, startup checks that the file reads declared fields and places block fields in text. If an app template file and its class both declare
a template for the same name, startup and `hinoki check` report the two
sources. Remove the class's `template` assignment to use the app file. Match the file name's capitalization to the class name on every platform. A file of the same name in a renderer's own `templates=` directory can replace a class template for that renderer. A `Schema` component can also iterate over validated
records. For example, with `rows: tuple[Order, ...]`, where `Order` is a
`Schema` with a `number` field, use
`{% for row in rows %}<li>{{ row.number }}</li>{% endfor %}`.

A class template reads its declared fields. Templates using the legacy
placeholder syntax check that each placeholder names a field of the right kind.

| Field type | Placeholder | Rendered as |
| --- | --- | --- |
| `str`, `int`, `float`, `Decimal`, `bool`, `date`, `datetime`, `UUID` or an `Enum`, each optionally with `None` | `{{ field }}`, escaped | the value as text (below) |
| `ui.Block`, `ui.Children` (a sequence of blocks), or a `tuple[ui.Block, ...]`, `list[ui.Block]` or `Sequence[ui.Block]`, optionally with `None` |  `{{ field }}` in text | the blocks rendered by Hinoki |

A value is rendered as text this way: `None` (an optional field) is empty, a `bool` is `true` or `false`, an `Enum` is its `.value`, a `date` is ISO, a `datetime` is converted to the application's timezone and shown as `YYYY-MM-DD HH:MM` (a naive one is taken as UTC), and everything else is `str(value)`. A `str` subclass such as `Raw` is just a `str`: it is escaped.

A value whose type does not match its field is a `ValidationError` when the component is built, with the field's path, as for any `Schema`; in a handler that is a `500`:

<!-- doctest: skip reason="fragment: Progress is defined outside this block" -->
```python
Progress(label="Packed", value="sixty")
# ValidationError: details=[ErrorDetail(path='value', code='type', message=...)]
```

A slot takes one block, a tuple or list of blocks, or nothing when it is optional. A list is kept as a tuple, and a single block given to a field typed `ui.Children` becomes a one-block tuple; a mismatch raises a `ValidationError` naming the field. A slot can require a specific block subclass, such as `body: ui.Text` or `links: tuple[ui.Link, ...]`. When the field is a union of sequence types, all items must fit the same union member. It holds only `hinoki.ui` blocks and components, never an admin `Form` or `ActionButton`. Slots may hold components that have slots; nesting deeper than 16 levels is a `TemplateError` (`components are nested more than 16 levels deep`). Place a slot between HTML tags. A template with no page tags can still use the legacy triple-brace slot syntax.

In a legacy template, a field of any other type (`dict`, `list[str]`, `Any`), a placeholder with no field, a field with no placeholder, `{{{ text_field }}}` and `{{ slot_field }}` are all refused at startup:

```text
component shop.components.Widget: field 'x' has the type dict[str, str]; a component field is text, a number, a date, a UUID, an Enum (optionally | None), or ui.Block or a tuple of them for a slot: templates have no logic, pass text or blocks
component shop.components.Widget: {{ y }} names no field
component shop.components.Widget: field 'y' has no placeholder
component shop.components.Widget: {{{ label }}} is a slot, but label is not a ui.Block: write {{ label }} so its value is escaped
component shop.components.Widget: {{ body }} holds blocks: place a slot with {{{ body }}}
```

A subclass of `ui.Component` without a `template` is an abstract base: it is never loaded and cannot render.

## A component is a `Schema`

A component class needs no decorator. It is a `Schema`, so it is keyword-only and frozen, validated when it is built, understood by mypy and the IDE, and it has the `Schema` methods. A subclass adds fields to its base.

<!-- doctest: skip reason="fragment: Progress is defined outside this block" -->
```python
Progress(label="Packed", value=60)  # a block
Progress("Packed", 60)  # TypeError: ... takes 1 positional argument but 3 were given
Progress.validate({"label": "Packed", "value": 60})  # from decoded JSON
```

The class is built the first time it is called, or when the application starts for every component it loads, so that a decorator can still follow the class statement. `dataclasses.fields(Progress)` called before that sees no field: `ui.fields(Progress)` builds the class first.

**Blocks have no JSON form.** A component (or any `Schema`) with a block field, at any depth, holds Python objects only. `validate` and `validate_json` refuse it, and a route that returns it or reads it from a request is refused when it registers, so it never reaches the OpenAPI document or MCP:

```text
TypeError: Card holds ui.Block fields (body); build it in Python, it cannot be read from JSON
RegistrationError: order_card: Card is a ui.Component (it holds ui.Block fields); return it inside a ui.Page with a ui.PageRenderer, not as JSON
```

Return it inside a `ui.Page` with a [`ui.PageRenderer`](https://hinoki.caspel.dev/dev/ui-pages.md).

### The decorated form

A class decorated with `@dataclasses.dataclass(frozen=True)` (with or without `slots=True`) keeps working as a plain frozen dataclass: it may be built positionally (`Progress("Packed", 60)`; mypy reports the positional call), a value of the wrong type is a `TemplateError` when it is rendered (`Progress.value must be int, not str`), and the `Schema` methods refuse it:

```text
TypeError: Progress is a dataclass component (it is decorated); remove @dataclasses.dataclass to use it as a Schema
```

Two forms fail when the module is imported: `@dataclasses.dataclass` without `frozen=True` (`TypeError: cannot inherit non-frozen dataclass from a frozen one`), and `abc.ABC` among the bases (`TypeError: metaclass conflict`).

## Register components

There is no list to pass to `Hinoki`. A component is checked in three ways:

1. **`components` in `hinoki.toml`.** An `[[apps]]` entry names the module that defines its components. The module is imported when the application starts (and by `hinoki check`), in the order of the apps' `requires`:

```toml
# hinoki.toml
[project]
application = "shop.main:app"
routes = "shop.routes:routes"

[[apps]]
name = "shop"
components = "shop.components"
```

2. **Discovery.** At startup Hinoki loads and checks every `ui.Component` subclass that is a module-level class of a module that is imported by then. A class created inside a function, replaced by a decorator or that is not reachable by its name from its module is not found this way.
3. **First render.** Any other component is loaded and checked the first time it is rendered, once per process. A bad one is then a `TemplateError`, so a `500`, that names the class, instead of a startup error.

A module that cannot be imported stops startup (`cannot import the components of app 'shop' (shop.components): No module named ...`). Importing a module defines classes and reads no file.

### Check before you serve

`hinoki check` loads and checks the same components without starting a server. A refused template makes it exit with status `2`:

```console
$ hinoki check
error: component shop.components.Widget: template line 1, column 8: a <script> element is refused: the page's CSP blocks inline script; load a script file with the page's scripts= (script)
```

`hinoki serve` stops with the same text as a `RegistrationError`. For a `Template.file`, the position is `path:line:column`:

```text
component shop.components.Widget: /srv/shop/shop/t.html:2:8: a <script> element is refused: the page's CSP blocks inline script; load a script file with the page's scripts= (script)
```

A file that is missing, over the limit or not UTF-8 names its path and the cause:

```text
component shop.components.Widget: /srv/shop/shop/t.html: cannot read it (No such file or directory)
component shop.components.Widget: /srv/shop/shop/t.html: a template is at most 65536 bytes
component shop.components.Widget: /srv/shop/shop/t.html: not valid UTF-8
```

## What a template may not contain

The check reads the HTML around every placeholder with a strict scanner (the one email templates use) and refuses a placeholder wherever escaping is not enough. It also refuses literal HTML that the page's [policy](https://hinoki.caspel.dev/dev/ui-components.md#under-the-content-security-policy) would block. Each message ends with the offending tag, attribute or placeholder name in parentheses.

| Refused | Example | Message after `template line L, column C:` |
| --- | --- | --- |
| a `<script>` | `<script>1</script>` | `a <script> element is refused: the page's CSP blocks inline script; load a script file with the page's scripts= (script)` |
| a `<style>` | `<style>p {}</style>` | `a <style> element is refused: the page's CSP blocks inline styles; use classes and a stylesheet (style)` |
| an event handler, literal or with a value | `<p onclick="go()">` | `an event handler attribute is refused: the page's CSP blocks inline script (onclick)` |
| a `style` attribute, literal or with a value | `<p style="color:red">` | `a style attribute is refused: the page's CSP blocks inline styles; use a class (style)` |
| `srcdoc` | `<p srcdoc="{{ x }}">` | `a srcdoc attribute is refused: it holds a whole document (srcdoc)` |
| a value in `srcset`, `imagesrcset`, `ping` or `xml:base` | `<img srcset="{{ x }}">` | `a value in a srcset attribute is refused (x)` |
| document-level elements | `<meta>`, `<link>`, `<base>` | `a document-level element is refused in a component (meta)` |
| embedding elements | `<object>`, `<embed>`, `<applet>`, `<frame>`, `<frameset>` | `an embedding element is refused in a component (object)` |
| elements whose content is not read as HTML | `<iframe>`, `<textarea>`, `<title>`, `<noscript>`, `<xmp>`, `<noembed>`, `<noframes>`, `<plaintext>` | `an element whose content is not read as html is refused (iframe)` |
| a `<form>` | `<form method="post">` | `a <form> is refused: ui components are read-only (form)` |
| an attribute that ties a control to a form or submits one: `form`, `formaction`, `formmethod`, `formenctype`, `formtarget`, `formnovalidate` | `<button form="f">` | `a form attribute is refused: ui components are read-only (form)` |
| SVG animation | `<animate>`, `<set>`, `<animatemotion>`, `<animatetransform>`, `<animatecolor>` | `an SVG animation element is refused: it can change a link's address (animate)` |
| `<!` declarations and CDATA | `<![CDATA[x]]>` | `a <! declaration or CDATA section is refused; only <!-- comments --> are allowed` |
| a value in an unquoted attribute, in a tag name or in an attribute name | `<a title={{ x }}>`, `<{{ x }}>`, `<p {{ x }}>` | `value placed where escaping is not enough: in a tag or attribute name, an unquoted attribute value or a bogus comment; quote the attribute (x)` |
| a slot anywhere but in text | `<a title="{{{ body }}}">` | `a slot {{{ }}} must stand in text, between tags (body)` |
| a value placed in the middle of a URL | `<a href="x{{ a }}">` | `a value in a URL attribute must start it or follow a fixed '/', '?', '#', 'http://', 'https://', 'mailto:' or 'tel:' (a)` |
| two values in a URL with no fixed start | `<a href="{{ a }}{{ b }}">` | `a URL attribute holds more than one value only after a fixed start: '/', '?', '#', 'http://', 'https://', 'mailto:' or 'tel:' (b)` |
| a character reference right after a value that starts a URL, before any `/`, `?` or `#` | `<a href="{{ a }}&#58;x">` | `a character reference (&) right after a URL value is refused: the browser decodes it and it could complete the scheme; put a literal '/', '?' or '#' before it (a)` |
| a template that ends inside a tag or comment | `<p title="{{ x }}` | `the template ends inside a tag, a comment or a declaration` |
| a stray `{{` | `<p>{{x</p>` | `{{ does not open a placeholder: write {{ name }} with a field name (letters, digits and _)` |

A full line reads, for example:

```text
component shop.components.Widget: template line 1, column 17: a URL attribute holds more than one value only after a fixed start: '/', '?', '#', 'http://', 'https://', 'mailto:' or 'tel:' (b)
```

Allowed: `{{ value }}` in text, in a comment and in a quoted attribute such as `class="{{ tone }}"` or `title="{{ text }}"`, and in a quoted URL attribute under the rules below. Comments `<!-- ... -->` are allowed; a value in one is escaped, so `-->` in it cannot close the comment.

### URLs

A placeholder in a URL attribute (`href`, `src`, `action`, `poster`, `cite`, `xlink:href`, and the other attributes that hold an address) is handled by where it stands:

* **It starts the attribute** (`href="{{ url }}"`, or `href="{{ url }}/edit"`): the value, with the literal text after it in the attribute, is checked when the component renders. An address with no scheme, or with `http`, `https`, `mailto` or `tel`, is kept and escaped. Any other value is replaced by `about:invalid`; no error is raised, so one bad record cannot turn a page into a `500`. The `hinoki.ui` logger then warns with the class and the field, never the value: `Link.url: an unsafe URL was replaced by about:invalid`.

| Value of `url` | Rendered `href` |
| --- | --- |
| `/orders/1`, `orders/1`, `?q=a:b`, `#top`, `//host/x` | unchanged |
| `https://example.com/a`, `mailto:a@b.c`, `tel:+39123` | unchanged |
| `javascript:alert(1)`, ` JaVaScRiPt:x`, `java<TAB>script:x`, `data:text/html,x`, `vbscript:x`, `ftp://x/y` | `about:invalid` |

The literal text after such a value may not hold a character reference (`&...;`) before its first `/`, `?` or `#`: the browser decodes `&#58;` or `&colon;` to `:`, so `href="{{ url }}&#58;alert(1)"` with `url` = `javascript` would build a scheme. `href="{{ url }}?a=1&amp;b=2"` is allowed.

* **It follows a fixed start** (`href="/orders/{{ id }}?next={{ next }}"`, after `/`, `?`, `#`, `http://`, `https://`, `mailto:` or `tel:`): any number of values may follow and each is only escaped, because the start already fixes the scheme.
* **Anywhere else** is refused at startup, because pieces such as `java` and `script:` could join into a scheme.

A value with a `"` in it cannot leave its attribute: `"><script>` renders as `&quot;&gt;&lt;script&gt;`.

## Style a component

Components carry no CSS: `<style>` and `style=` are refused, so a component names classes and a stylesheet defines them.

* **On a ui page**, list the stylesheet on the renderer or the page: `ui.PageRenderer(stylesheets=["/static/app.css"])`. Serve it with [`http.Static`](https://hinoki.caspel.dev/dev/static-files.md).
* **In the admin**, put the rules in `admin.css` of the directory given as `Admin(templates="admin_ui")`. See [style components in the admin](https://hinoki.caspel.dev/dev/admin-customize.md#style-components-in-the-admin).

## Under the content-security-policy

The admin and every ui page send `default-src 'self'` with no `'unsafe-inline'`, so a browser would silently drop an inline script, an inline style, a `style=` attribute and an `on*=` handler. Hinoki refuses each of them in a component when the application starts instead of letting the browser hide them, and the message says what to use: a class, a stylesheet file, or a script file named in `scripts=`. A page cannot load a stylesheet or script from another origin either: `stylesheets` and `scripts` accept same-origin paths only.

## See also

* [Build HTML pages from blocks](https://hinoki.caspel.dev/dev/ui-pages.md)
* [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)
* [Serve static files](https://hinoki.caspel.dev/dev/static-files.md)
* [Email templates](https://hinoki.caspel.dev/dev/email-templates.md), which use the same scanner for HTML mail
