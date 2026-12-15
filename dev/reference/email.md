# Email API

- `hinoki.mail.Message(...)`: One email. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Message)

- `hinoki.mail.Address(email: 'str', name: 'str | None' = None) -> None`: A mailbox: a bare addr-spec and an optional display name. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Address)

- `hinoki.mail.Attachment(filename: 'str', content: 'bytes', content_type: 'str' = 'application/octet-stream') -> None`: A file attached to a message; ``content_type`` is ``type/subtype``. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Attachment)

- `hinoki.mail.InlineImage(content_id: 'str', content: 'bytes', content_type: 'str', filename: 'str | None' = None) -> None`: An inline resource referenced from HTML via ``cid:<content_id>``. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.InlineImage)

- `hinoki.mail.SentMail(message_id: 'str', recipients: 'tuple[str, ...]', attempts: 'int', raw: 'bytes | None' = None, message: 'Message | None' = None) -> None`: What ``send`` returns. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.SentMail)

- `hinoki.mail.Mailer(settings: 'EmailSettings', templates: 'Sequence[TemplateBase]' = ()) -> 'None'`: The email resource of one worker: it owns the connection pool of the ``smtp`` backend, so create it inside a running worker (``EmailModule`` does) and never…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Mailer)

- `hinoki.mail.EmailModule(settings: 'EmailSettings', templates: 'Sequence[TemplateBase]' = ()) -> 'None'`: Opens a ``Mailer`` in each worker's lifespan and provides it (``ctx.get(Mailer)``); installed automatically by an ``email: EmailSettings`` field. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.EmailModule)

- `hinoki.mail.EmailError(...)`: A message was refused or could not be delivered. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.EmailError)

- `hinoki.mail.EmailErrorKind(*values)`: Enum where members are also (and must be) strings. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.EmailErrorKind)

- `hinoki.mail.Layout(*, name: 'str', html: 'str', text: 'str | None' = None) -> 'None'`: A reusable wrapper around email templates (e.g. shared header and footer), with a ``{% content %}`` marker where the template body is inserted. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Layout)

- `hinoki.mail.Template(...)`: An email template: a subject, an HTML body and optionally a text body, written in the small template language of ``docs/email-templates.md``. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Template)

- `hinoki.mail.TemplateBase(*, name: 'str', description: 'str | None', context_type: 'type[Schema] | None', origin: '_CompiledTemplates | Path', layout: 'Layout | None' = None) -> 'None'`: What every template is, whatever its context type: the name registries key on, a description, the file it is read from (if any) and the context ``Schema`` (if…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.TemplateBase)

- `hinoki.mail.TemplateError(*, template: 'str', problems: 'Sequence[TemplateProblem]', truncated: 'bool' = False) -> 'None'`: A template is invalid or cannot be rendered. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.TemplateError)

- `hinoki.mail.TemplateReason(*values)`: Why a template was refused: the names the engine reports. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.TemplateReason)

- `hinoki.mail.TemplateProblem(reason: 'TemplateReason', part: 'str | None' = None, line: 'int | None' = None, column: 'int | None' = None, variable: 'str | None' = None) -> None`: One thing wrong with a template. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.TemplateProblem)

- `hinoki.mail.RenderedTemplate(subject: 'str', text: 'str', html: 'str') -> None`: The three parts of a rendered template. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.RenderedTemplate)

- `hinoki.mail.Context`: Type alias. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Context)

- `hinoki.mail.Value`: Type alias. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.Value)

- `hinoki.mail.send(message: 'Message') -> 'SentMail'`: Send ``message`` synchronously through the current worker's mailer; runs on the worker's event loop via ``run_sync`` and refuses to run on the event loop…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.send)

- `hinoki.mail.asend(message: 'Message') -> 'SentMail'`: Send ``message`` asynchronously through the current worker's mailer. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.asend)

- `hinoki.mail.use(mailer: 'Mailer | None') -> 'Iterator[Mailer | None]'`: Make ``mailer`` the current one inside the block (the runtime does this for every request, startup hook and management command); ``None`` clears it. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mail.use)

## Durable queue

- `hinoki.mailqueue.EmailQueue(...)`: The outbox: enqueue, observe and administer queued messages. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.EmailQueue)

- `hinoki.mailqueue.EmailQueueWorker(...)`: Delivers queued messages through a ``Mailer``, at most ``concurrency`` at a time, each bounded by ``send_timeout`` seconds (which must be less than the…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.EmailQueueWorker)

- `hinoki.mailqueue.EmailQueueModule(queue: 'EmailQueue | None' = None) -> 'None'`: Provides the ``EmailQueue`` to handlers and commands as a resource. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.EmailQueueModule)

- `hinoki.mailqueue.QueuedMail(...)`: The state of one queued message, without its content. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.QueuedMail)

- `hinoki.mailqueue.QueueStats`: dict() -> new empty dictionary dict(mapping) -> new dictionary initialized from a mapping object's (key, value) pairs dict(iterable) -> new dictionary…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.QueueStats)

- `hinoki.mailqueue.WorkerStats`: dict() -> new empty dictionary dict(mapping) -> new dictionary initialized from a mapping object's (key, value) pairs dict(iterable) -> new dictionary…. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.WorkerStats)

- `hinoki.mailqueue.EmailQueueError`: The queue refused an operation (a bad setting or a bad argument). [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.EmailQueueError)

- `hinoki.mailqueue.EmailQueueFull`: ``max_pending`` messages are already waiting or being sent. [reference](https://hinoki.caspel.dev/dev/reference/email/#hinoki.mailqueue.EmailQueueFull)
