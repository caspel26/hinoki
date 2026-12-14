# UI pages and components API

`from hinoki import ui`. Guides: [build HTML pages from blocks](https://hinoki.caspel.dev/dev/ui-pages.md), [build your own components](https://hinoki.caspel.dev/dev/ui-components.md). The blocks are shared with the [admin](https://hinoki.caspel.dev/dev/reference/admin.md): `admin.Table is ui.Table`.

## Pages

- `hinoki.ui.Page(...)`: A whole HTML page: ``title`` (the ``<h1>``, and ``<title>`` unless ``head_title`` is given), an optional ``subtitle``, ``heading=False`` to omit the page…. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Page)

- `hinoki.ui.PageRenderer(...)`: Renders a ``ui.Page`` as a complete HTML document with a theme. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.PageRenderer)

`PageRenderer.response_headers(value)` returns the `Content-Security-Policy` and `Cache-Control: no-store` headers that are added to every page it renders. It overrides [`Renderer.response_headers`](https://hinoki.caspel.dev/dev/reference/codecs.md), which adds none.

## Components

- `hinoki.ui.Component() -> None`: The base class of custom components: a ``Schema`` with a ``template``. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Component)

- `hinoki.ui.Template(source: 'str') -> 'None'`: A component's template: ``Template(source)`` inline (the same as a plain ``str``), or ``Template.file(path)`` read when the component is loaded, never at…. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Template)

- `hinoki.ui.TemplateError(*args: 'object', problems: 'Sequence[PageProblem]' = (), truncated: 'bool' = False) -> 'None'`: A template cannot be compiled or rendered with the values given. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.TemplateError)

- `hinoki.ui.fields(cls: 'type[Component]') -> 'tuple[dataclasses.Field[Any], ...]'`: The fields of a component class, prepared first: ``dataclasses.fields`` called before the class is first used sees no field yet. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.fields)

- `hinoki.ui.use(name: 'str', /, **values: 'object') -> 'Use'`: The component ``name`` with ``values``, as a block. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.use)

- `hinoki.ui.check_uses(target: 'UseTarget', renderer: 'PageRenderer | Templates') -> 'None'`: Deterministically verify every literal ``ui.use(...)`` call in ``target`` (a module, callable, ``.py`` file or directory) against ``renderer`` without relying…. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.check_uses)

- `hinoki.ui.Use(name: 'str', values: 'Mapping[str, object]') -> 'None'`: A component to render by name, with its values: what ``ui.use`` returns. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Use)

## Blocks

- `hinoki.ui.Block()`: The base class of every block a page or a section holds. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Block)

- `hinoki.ui.Section(title: 'str', *blocks: 'Block | Literal[False] | None', css_class: 'str' = '', attrs: 'Mapping[str, str] | None' = None) -> 'None'`: A titled card holding other blocks; sections do not nest. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Section)

- `hinoki.ui.Text(text: 'str', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A paragraph. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Text)

- `hinoki.ui.Notice(text: 'str', kind: 'str' = 'info', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A message box; ``kind`` is ``"info"``, ``"ok"`` or ``"error"``. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Notice)

- `hinoki.ui.Table(...)`: A plain read-only table. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Table)

- `hinoki.ui.Details(fields: 'Mapping[str, Cell]', empty: 'str' = 'Nothing to show.', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A record's labelled values, one per line: ``Details({"Title": post.title})``. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Details)

- `hinoki.ui.Stats(*stats: 'Stat', css_class: 'str' = '', attrs: 'Mapping[str, str] | None' = None) -> 'None'`: A row of stat cards. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Stats)

- `hinoki.ui.Chart(...)`: A block that plots numbers: ``Chart("bar", days, {"Ratings": counts})``. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Chart)

- `hinoki.ui.Link(label: 'str', href: 'str', icon: 'str' = 'settings', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A link: a block of its own on a page or in a section, a table cell or a detail value, or an extra admin sidebar link (``icon`` is used there). [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Link)

## Values in blocks

- `hinoki.ui.Badge(label: 'str', tone: 'Tone | str' = <Tone.NEUTRAL: 'neutral'>, icon: 'str' = 'circle-check') -> None`: A status pill. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Badge)

- `hinoki.ui.Avatar(name: 'str') -> None`: A person: initials in a circle plus the name. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Avatar)

- `hinoki.ui.Stat(...)`: A dashboard card. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Stat)

- `hinoki.ui.Tone(*values)`: The color role of a badge, stat or event. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Tone)

## Themes

- `hinoki.ui.Theme(...)`: Theme(name: 'str', label: 'str', edit: 'str', light: 'Mapping[str, str]', dark: 'Mapping[str, str]', fixed: 'Mapping[str, str]', default_mode: 'str' =…. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.Theme)

- `hinoki.ui.THEMES`: dict() -> new empty dictionary dict(mapping) -> new dictionary initialized from a mapping object's (key, value) pairs dict(iterable) -> new dictionary…. [reference](https://hinoki.caspel.dev/dev/reference/ui/#hinoki.ui.THEMES)
