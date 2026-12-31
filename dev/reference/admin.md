# Admin API

- `hinoki.admin.Admin(...)`: The admin site: prefix, access policy, theme and registered models. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Admin)

- `hinoki.admin.ModelAdmin() -> 'None'`: How one model appears in the admin. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ModelAdmin)

- `hinoki.admin.BulkAction(...)`: A confirmed action for selected rows in a model's admin list. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.BulkAction)

- `hinoki.admin.Choices(load: 'Callable[[Caller[Any]], Awaitable[Sequence[tuple[object, str]]]]') -> None`: Fills a form field's select: ``Annotated[UUID, admin.Choices(loader)]``, where ``async loader(principal)`` returns ``(value, label)`` pairs. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Choices)

- `hinoki.admin.Inline(model: 'type[Model]', fields: 'tuple[str, ...]', fk: 'str' = '', readonly: 'bool' = False, limit: 'int' = 50) -> None`: Child rows edited or viewed on their parent's page: ``fields`` of ``model``, whose foreign key ``fk`` points at the parent. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Inline)

- `hinoki.admin.ActionForm(key: 'str', action: 'str', submit: 'str' = 'Save', initial: 'Mapping[str, Any]' = <factory>, return_to: 'str' = '') -> None`: A form that posts to one ``@site.action``; build it with ``page.action_form``. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ActionForm)

- `hinoki.admin.ActionOutcome(summary: 'str', counts: 'Mapping[str, int]' = <factory>, issues: 'tuple[RowIssue, ...]' = (), omitted: 'int' = 0) -> None`: What an action did: ``summary``, named ``counts`` (``{"Imported": 40, "Duplicates": 2}``) and the ``issues`` per row. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ActionOutcome)

- `hinoki.admin.RowIssue(row: 'int', message: 'str') -> None`: One row that could not be imported: its 1-based number and why. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.RowIssue)

- `hinoki.admin.StreamDownload(chunks: 'AsyncIterable[bytes | str]', filename: 'str', media_type: 'str' = 'text/csv; charset=utf-8') -> None`: A streamed safe file download returned by an admin page handler. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.StreamDownload)

- `hinoki.admin.spreadsheet_text(value: 'object') -> 'str'`: Return ``value`` as text escaped against spreadsheet formula injection. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.spreadsheet_text)

- `hinoki.admin.HistorySource`: Type alias. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.HistorySource)

- `hinoki.admin.Theme(...)`: Theme(name: 'str', label: 'str', edit: 'str', light: 'Mapping[str, str]', dark: 'Mapping[str, str]', fixed: 'Mapping[str, str]', default_mode: 'str' =…. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Theme)

- `hinoki.admin.Avatar(name: 'str') -> None`: A person: initials in a circle plus the name. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Avatar)

- `hinoki.admin.Badge(label: 'str', tone: 'Tone | str' = <Tone.NEUTRAL: 'neutral'>, icon: 'str' = 'circle-check') -> None`: A status pill. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Badge)

- `hinoki.admin.Tab(label: 'str', filters: 'Mapping[str, Any]' = <factory>) -> None`: A saved filter shown as a tab: ``Tab("Drafts", {"published": False})``. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Tab)

- `hinoki.admin.Filter(field: 'str', ops: 'tuple[str, ...]' = (), label: 'str' = '') -> None`: A list filter on a column, or on a column of a forward relation (``"author__name"``): ``Filter("price", ops=("gte", "lte"))``. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Filter)

- `hinoki.admin.Fieldset(title: 'str', fields: 'tuple[str, ...]', collapsed: 'bool' = False) -> None`: A titled group of form fields; ``collapsed`` renders it closed. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Fieldset)

- `hinoki.admin.Extra(name: 'str', label: 'str', kind: 'str', note: 'str' = '', choices: 'tuple[tuple[str, str], ...]' = ()) -> None`: A form field that is not a column of the model. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Extra)

- `hinoki.admin.Refusal`: A write the admin refuses with a message meant for the person: raised from ``save`` or ``remove``, it is shown on the form and rolls the write back. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Refusal)

- `hinoki.admin.Event(text: 'str', when: 'str', icon: 'str' = 'pencil', tone: 'Tone | str' = <Tone.ACCENT: 'accent'>) -> None`: One line of the recent-activity panel. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Event)

- `hinoki.admin.Link(label: 'str', href: 'str', icon: 'str' = 'settings', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A link: a block of its own on a page or in a section, a table cell or a detail value, or an extra admin sidebar link (``icon`` is used there). [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Link)

- `hinoki.admin.Stat(...)`: A dashboard card. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Stat)

- `hinoki.admin.Page(*blocks: 'Block', subtitle: 'str' = '') -> 'None'`: What a handler returns to show a page: blocks under the page header. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Page)

- `hinoki.admin.PageRequest(...)`: What a page handler receives. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.PageRequest)

- `hinoki.admin.ActionRequest(...)`: What an ``@site.action`` handler receives. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ActionRequest)

- `hinoki.admin.Confirmation(title: 'str', body: 'str', blocks: 'tuple[Block, ...]' = (), submit: 'str' = '', tone: 'Tone | str' = '', can_confirm: 'bool' = True) -> None`: The title, text, and optional read-only preview blocks of a confirmation page. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Confirmation)

- `hinoki.admin.ConfirmContext(...)`: What a confirmation is about. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ConfirmContext)

- `hinoki.admin.ActionButton(label: 'str', action: 'str', tone: 'Tone | str' = <Tone.NEUTRAL: 'neutral'>, return_to: 'str' = '', confirm: 'str' = '') -> None`: A POST button targeting an ``@site.action`` inside the admin, with CSRF. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.ActionButton)

- `hinoki.admin.AuditEntry(...)`: A structured audit record staged by an ``@site.action`` handler and persisted by the admin's ``audit=`` sink inside the action's transaction. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.AuditEntry)

- `hinoki.admin.Download(content: 'bytes | str', filename: 'str', media_type: 'str' = 'text/csv; charset=utf-8') -> None`: A safe file download returned by an admin page handler. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Download)

- `hinoki.admin.Redirect(...)`: Answer ``303`` back to the current page (or to ``to=`` inside the admin), optionally with a notice declared in ``notices=`` and extra query parameters. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Redirect)

`Block` is the base class of every page block (`Section`, `Text`, `Notice`, `Table`, `Details`, `Stats`, `Chart`, `Link`, `Form`, `ActionButton` and any [`ui.Component`](https://hinoki.caspel.dev/dev/reference/ui.md#hinoki.ui.Component)); annotate a block function that returns several blocks as `tuple[Block, ...]`. It is the class `hinoki.ui.Block`, and the read-only blocks are the classes of [`hinoki.ui`](https://hinoki.caspel.dev/dev/reference/ui.md).

- `hinoki.admin.Section(title: 'str', *blocks: 'Block | Literal[False] | None', css_class: 'str' = '', attrs: 'Mapping[str, str] | None' = None) -> 'None'`: A titled card holding other blocks; sections do not nest. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Section)

- `hinoki.admin.Text(text: 'str', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A paragraph. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Text)

- `hinoki.admin.Notice(text: 'str', kind: 'str' = 'info', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A message box; ``kind`` is ``"info"``, ``"ok"`` or ``"error"``. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Notice)

- `hinoki.admin.Table(...)`: A plain read-only table. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Table)

- `hinoki.admin.Details(fields: 'Mapping[str, Cell]', empty: 'str' = 'Nothing to show.', *, css_class: 'str' = '', attrs: 'Mapping[str, str]' = mappingproxy({})) -> None`: A record's labelled values, one per line: ``Details({"Title": post.title})``. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Details)

- `hinoki.admin.DetailPage()`: One row's read-only admin page. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.DetailPage)

- `hinoki.admin.Stats(*stats: 'Stat', css_class: 'str' = '', attrs: 'Mapping[str, str] | None' = None) -> 'None'`: A row of stat cards. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Stats)

- `hinoki.admin.Form(submit: 'str' = 'Save', initial: 'Mapping[str, Any]' = <factory>, cancel: 'str' = '') -> None`: The page's ``form=`` schema as a form. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Form)

- `hinoki.admin.FormError(errors: 'Mapping[str, str]') -> 'None'`: Raised by a page or action handler to refuse a submitted form with one message per field (``""`` is a message for the whole form). [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.FormError)

- `hinoki.admin.THEMES`: dict() -> new empty dictionary dict(mapping) -> new dictionary initialized from a mapping object's (key, value) pairs dict(iterable) -> new dictionary…. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.THEMES)

- `hinoki.admin.action(label: 'str' = '', *, confirm: 'ConfirmText[Any]' = '', notices: 'Mapping[str, str]' = {}) -> 'Callable[[F], F]'`: Declare a bulk action on a ``ModelAdmin`` method. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.action)

- `hinoki.admin.Tone(*values)`: The color role of a badge, stat or event. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.Tone)

- `hinoki.admin.users.limits.LoginWindow(limit: 'int' = 10, window: 'int' = 60, clock: 'Callable[[], float]' = monotonic) -> 'None'`: At most ``limit`` attempts per ``window`` seconds from one address. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.users.limits.LoginWindow)

- `hinoki.admin.users.limits.DatabaseLoginWindow(limit: 'int' = 10, window: 'int' = 60, clock: 'Callable[[], datetime]' = utc_now, timeout: 'float' = 0.5) -> 'None'`: At most ``limit`` attempts per ``window`` seconds from one address on one route, counted by the shared ``RateLimit`` in the ``hinoki_admin_rate_limits``…. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.users.limits.DatabaseLoginWindow)

- `hinoki.admin.users.mfa.AdminMfaService(accounts: 'AdminAccounts') -> 'None'`: Enrolment, confirmation, challenge, recovery and revocation of one admin. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.admin.users.mfa.AdminMfaService)

- `hinoki.mfakeys.KeyRing(keys: 'Sequence[tuple[str, bytes]]') -> 'None'`: ``hinoki.keyring.KeyRing`` with the admin's messages. [reference](https://hinoki.caspel.dev/dev/reference/admin/#hinoki.mfakeys.KeyRing)
