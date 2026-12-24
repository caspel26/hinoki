# Page templates and components

Pages, the admin and your own components share one template language. It is in the `{% %}` family that [email templates](https://hinoki.caspel.dev/dev/email-templates.md) use: `{{ value }}`, `{% if %}`, `{% for %}` and comments, plus **components**, invoked with `{% use Name %}`. A template has no expressions, filters or calls: Python computes, the template places.

Every template is compiled in Rust when the application starts. The compiler reads the HTML around every value and every tag, refuses each place where escaping cannot protect a value, and checks every component call against the component it calls. A mistake stops startup with the file, the line and the column, instead of showing up in a page.

## A component is a file

A component is a file `components/Name.html` in a templates directory. Its name is the file name, starting with an uppercase letter. Its parameters are the names the template reads; there is nothing to declare.

```html
{# templates/components/Pill.html #}
<a class="pill" href="{{ href }}"{% if active %} aria-current="page"{% endif %}>{{ label }}{% if count %} <span class="count">{{ count }}</span>{% endif %}</a>
```

Name the directory in `hinoki.toml`, relative to that file:

```toml
# hinoki.toml
[ui]
templates = "templates"
```

and place the component from a handler with `ui.use`:

```python
# shop/pages.py
from hinoki import http, ui

pages = ui.PageRenderer(site="Shop")


@http.get("/inbox", renderers=[pages])
async def inbox() -> ui.Page:
    return ui.Page(
        ui.use("Pill", href="/inbox", label="Inbox", active=True, count=3),
        title="Inbox",
    )
```

The page holds

```html
<a class="pill" href="/inbox" aria-current="page">Inbox <span class="count">3</span></a>
```

`ui.use` returns a block (`ui.Use`), so it goes anywhere a block goes: in a `ui.Page`, a `ui.Section`, a table cell, a `ui.Details` value, an admin page, or the `children` of another `ui.use`.

## Where components come from

A renderer looks a component name up in these places, and the first one that has the file wins:

1. the renderer's own directory, `ui.PageRenderer(templates="pages_ui")`;
2. the components of a [theme directory](https://hinoki.caspel.dev/dev/themes.md#components) and its parents;
3. the app's templates directory, `[ui] templates` in `hinoki.toml`;
4. the built-in components of the admin and ui pages (`Badge`, `Panel`, `Empty`, ...), listed in `hinoki.ui.contexts`.

A directory adds components: a file with the name of a built-in component is refused (`Badge is a built-in component; a templates directory adds components and does not replace a built-in one`). Every page renderer and every admin included in the application reads the app's templates directory. `ui.PageRenderer(templates=...)` is that renderer's alone; a relative path is resolved against the current directory when the renderer starts.

The directories are read when each worker starts (`Hinoki.prepare()`), never when a renderer is created or a module is imported. In a directory:

* a component file sits directly in `components/` and is named `Name.html`, with an uppercase first letter, then letters and digits;
* any other `.html` file, at the top of the directory or deeper under `components/`, is refused with the rule it breaks; other files are ignored;
* a symbolic link is refused;
* a template is at most 64 KiB of UTF-8;
* the old lowercase admin names (`shell.html`, `navitem.html`, ...) are refused with their component name. Only `Admin(templates=...)` still reads them ([customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)).

A directory that does not exist stops startup:

```text
RegistrationError: [ui] templates in hinoki.toml: the directory /srv/shop/templats does not exist (resolved against /srv/shop, the directory of hinoki.toml)
RegistrationError: PageRenderer(templates='pages_ui'): the directory /srv/shop/pages_ui does not exist (resolved against /srv/shop, the current directory)
```

## The language

| Write | Meaning |
| --- | --- |
| `{{ order.title }}` | a value, escaped for where it stands; a block of HTML (`children`, a section) renders as HTML, in text only |
| `{% if order.paid %}…{% elif not order.sent %}…{% else %}…{% endif %}` | branches on truthiness; `not` negates. There are no comparisons |
| `{% for line in order.lines %}…{% empty %}…{% endfor %}` | a loop over a list or a tuple, with `loop.index` (from 1), `loop.first` and `loop.last`; `empty` runs when there is nothing to loop over |
| `{% use Badge tone="ok" label=order.status /%}` | a component with no content: note the `/%}` |
| `{% use Panel title="Actions" %}…{% enduse %}` | a component with content, which it places with `{{ children }}` |
| `{% section footer %}…{% endsection %}` | inside a `use` body: a named section, which the component places with `{{ footer }}` |
| `{# comment #}` | removed from the output; it may span lines |
| `&#123;{ x }}` | the literal text `{{ x }}`: a `{` right before `{`, `%` or `#` is written as `&#123;` |

**Values.** A value is a name or a dotted path such as `order.customer.name`, at most 8 parts. A path reads a key of a `dict` (or a `MappingProxyType`) or a field of a record: a `Schema`, a dataclass or another class whose fields are plain attributes. A property, a method or a class with `__getattr__` is refused when it is read ("compute it in Python and pass it as a field"). When a part of a path is `None`, the whole path is `None`: false in a test and nothing in the output. A missing key or field on a value that is not `None` is a `TemplateError` with the template's position.

A value is shown as text this way: `None` is empty, a `bool` is `true` or `false`, an `Enum` is its `.value`, a `date` is ISO, a `datetime` is `YYYY-MM-DD HH:MM` in the application's timezone, and anything else is `str(value)`. A `Secret` is refused.

**Lexical rules.** `{{`, `{%` and `{#` open a tag; a lone `{`, `}`, `%` or `#` is text, so `50%`, `#top` and `{}` need no escaping. Anything that opens like a tag and does not parse is an error with its position, never literal text. A `{% %}` tag or a comment alone on its line removes that line from the output. `loop`, `children`, `true`, `false` and the tag words (`if`, `for`, `use`, `section`, `parent`, ...) are reserved: they cannot be parameters, loop variables or section names.

**Calling a component.** `{% use Name ... %}` takes attributes in these forms: `title=order.title` (a path), `tone="ok"` (a literal in double quotes, at most 256 bytes), `open=true` or `open=false`, `limit=5`, and a bare `label`, short for `label=label`. A component sees only what it is passed: it cannot read its caller's values. Sections render in the **caller's** scope and arrive in the component as blocks of HTML. A loop variable may not have the name of a parameter of its component; an inner loop variable hides an outer one of the same name.

## Parameters are inferred

A parameter is a top-level name the template reads: in `{{ }}`, in an `if` or `elif` test, as the source of a `for`, or as an attribute it passes to another component. `children` is a parameter when the template reads it, and so is each section name. A loop variable is not.

A parameter is **optional** when every read of it is guarded by an `{% if %}` or `{% elif %}` on it, or on a path that starts with it (`{% if user.name %}` guards `user`); otherwise it is **required**. A missing optional parameter is `None`. So `{% if note %}{{ note }}{% else %}No note{% endif %}` makes `note` optional with a default text. A component with `{{ children }}` outside any `if` needs a body or `children`.

```html
{# templates/components/OrderCard.html #}
<article class="order">
  <h3>Order {{ order.number }}</h3>
  {% if order.lines %}
  <ul>
    {% for line in order.lines %}
    <li class="{% if loop.last %}last{% endif %}">{{ loop.index }}. {{ line.quantity }} × {{ line.name }}</li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="muted">No lines yet.</p>
  {% endif %}
  {% if note %}<p class="note">{{ note }}</p>{% endif %}
  {{ children }}
  {% if actions %}<footer>{{ actions }}</footer>{% endif %}
</article>
```

`OrderCard` needs `order` and `children`; `note` and the `actions` section are optional. Another component calls it with a body and a section:

```html
{# templates/components/Orders.html #}
{% for order in orders %}
{% use OrderCard order=order %}
  <p>Ship today</p>
  {% section actions %}{% use Pill href=order.url label="Open" /%}{% endsection %}
{% enduse %}
{% empty %}
<p>No orders.</p>
{% endfor %}
```

The `empty` branch runs outside the loop body. In the example above,
neither `order` nor `loop.index` is available in the “No orders” paragraph.
Using either there fails compilation. Inside a nested loop’s `empty`
branch, `loop.index` refers to the enclosing iteration.

## From Python: `ui.use`

<!-- doctest: skip reason="signature sketch, not code" -->
```python
ui.use(name, /, **values) -> ui.Use
```

* `name` is a component name, `[A-Z][A-Za-z0-9]*`; anything else is a `ValueError`.
* A value that is a `ui.Block`, or a non-empty list or tuple of blocks, is rendered by Hinoki and placed as HTML; for `children`, an empty list is an empty block too. Anything else is data: text, numbers, records, lists of records. A `Raw` string or any other `str` given to `ui.use` is text and is escaped.
* The blocks inside a `ui.use` are rendered without the admin's own blocks (`Form`, `ActionButton`), as inside a `ui.Component`, and nest at most 16 levels.

<!-- doctest: skip reason="fragment: ui is defined outside this block" -->
```python
ui.use(
    "Orders",
    orders=[
        {"number": "A-7", "url": "/orders/7", "lines": [{"name": "Tea", "quantity": 2}]}
    ],
)
ui.use("OrderCard", order=order, children=[ui.Text("Ship today")])
```

The names are checked twice:

* **When `ui.use` is called**, against every renderer and admin already prepared in the process. A name that none of them knows, or a parameter that no renderer's component of that name takes, is a `TypeError`. Before any renderer is prepared (at import, for example), the call is not checked yet.

  ```text
  TypeError: ui.use('Pill', hreff=...): Pill has no parameter hreff in any configured theme; did you mean href?
  TypeError: ui.use('Pil'): no component named Pil in any configured renderer; did you mean Pill?
  ```

* **When a renderer places it**, against the component that renderer resolves, since two renderers may have different files for one name. A missing required parameter, an unknown one or an unknown component is a `TemplateError`, so a `500`, that names the page and the theme:

  ```text
  TemplateError: ui.use('Pill') placed by ui page 'Inbox' (theme studio): Pill (templates/components/Pill.html): Pill needs href
  ```

When one component needs different parameters in two prepared renderers, preparing the second logs a warning on the `hinoki.ui` logger: `Tag needs hint in ui.PageRenderer(theme='studio', assets='/_other') (theme studio) but not in ui.PageRenderer(theme='studio', assets='/_ui') (theme studio); ui.use calls must pass it`.

## Checked at startup

When a worker starts, each renderer compiles every component it can reach and composes them: every `{% use %}` names a component that exists, passes only its parameters, passes each required one and each section the component places, and passes nothing twice. A block (`children` or a section) passed to a parameter the component places inside an attribute is refused there too. Cycles, components nested more than 16 levels deep and a page that would expand to more than 1,000,000 nodes are refused. Every problem of every template is listed, at most 20 per template; the message is the first one.

```text
templates/components/Bar.html:2:6: {% use Pill /%}: Pill has no parameter hreff; did you mean href? Its parameters are active (optional), count (optional), href, label
templates/components/Bar.html:2:6: {% use Pill /%}: Pill needs href (read outside any {% if %} at templates/components/Pill.html:1:26)
templates/components/Bar.html:1:9: {% use Pill %}: Pill does not place children; Its parameters are active (optional), count (optional), href, label
templates/components/Bar.html:1:9: {% use Pill href="/" label="x" label="y" /%}: label is given twice
templates/components/Bad.html:1:4: unknown tag {% iff x %}; did you mean {% if %}? Blocks are if and for; a component name starts with an uppercase letter
templates/components/Bad.html:1:4: {{ name|upper }}: only a name or a dotted path goes inside {{ }}; format the value in Python
templates/components/Bad.html:1:4: {% for href in rows %}: the loop variable href has the name of a parameter of this component; choose another name
```

`hinoki check` composes the app's templates directory with the built-in components without starting a server, and exits with status `2` on a problem:

```console
$ hinoki check
error: templates/components/Bar.html:1:7: {% use Nowhere /%}: no component named Nowhere; (looked in app templates, built-in)
```

## Where values and tags may go

The page sends a strict content-security-policy (`default-src 'self'`, no `'unsafe-inline'`), so a browser would silently drop inline script and style. A component template refuses them at startup instead, and refuses every place where escaping cannot protect a value:

| Refused | Message |
| --- | --- |
| `<script>` | `a <script> element is refused: the page's CSP blocks inline script; load a script file with the page's scripts=` |
| an event handler such as `onclick` | `an event handler attribute is refused: the page's CSP blocks inline script (onclick)` |
| a `style` attribute | `a style attribute is refused: the page's CSP blocks inline styles; use a class` |
| a `<form>` | `a <form> is refused: ui components are read-only` |
| a value in an unquoted attribute, a tag name or an attribute name | `{{ x }} is refused in the unquoted value of the href attribute of <a>: escaping is not enough there` |
| a block tag inside an address | `{% if %} is refused inside the value of href: a block tag in an address could build its scheme; build the address in Python` |
| a component or a section inside a tag | `{% use B /%} is refused inside a tag: components and sections go in text, between tags` |

The same elements and attributes as for [`ui.Component`](https://hinoki.caspel.dev/dev/ui-components.md#what-a-template-may-not-contain) are refused (`<style>`, `<iframe>`, `<meta>`, `<link>`, `srcdoc`, SVG animation, ...). A block tag may sit in text, between whole attributes of a start tag (`<a href="{{ href }}"{% if active %} aria-current="page"{% endif %}>`), or inside a quoted value that is not an address, `on*` or `style` (`class="btn{% if primary %} primary{% endif %}"`); each branch must end where it started.

**Addresses.** A value in an address attribute (`href`, `src`, `action`, `poster`, `xlink:href`, ...) is checked when the page renders, together with the literal text around it up to the first `/`, `?` or `#`. An address with no scheme, or with `http`, `https`, `mailto` or `tel`, is kept and escaped; anything else (`javascript:`, `data:`, ...) becomes `about:invalid`, and the `hinoki.ui` logger warns with the component and the value's name, never the value: `Pill.href: an unsafe URL was replaced by about:invalid`.

A fully literal address (`href="javascript:x()"`, `src="data:..."`) is checked when the template is compiled: a scheme other than these, or a character reference (`&...`) before the scheme, is refused. A theme or an `Admin(templates=...)` directory also loads nothing from another origin and places `{{ csrf }}` only in the form's csrf input ([theme security](https://hinoki.caspel.dev/dev/themes.md#security)).

## Limits

* 64 KiB per template, 10,000 nodes per template, `if` and `for` nested 16 deep.
* Components nested 16 deep; a page that expands to more than 1,000,000 nodes is refused at startup.
* One render may loop again over lists it already looped over for at most 100,000 items in total; the first loop over each list is free.
* A rendered page is at most 64 MiB.

## See also

* [Build HTML pages from blocks](https://hinoki.caspel.dev/dev/ui-pages.md)
* [Build your own components](https://hinoki.caspel.dev/dev/ui-components.md), for components with a Python class
* [Customize the admin](https://hinoki.caspel.dev/dev/admin-customize.md)
* [Email templates](https://hinoki.caspel.dev/dev/email-templates.md), the same tag family for mail
