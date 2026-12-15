---
description: API reference for email messages, senders and templates.
---

# Email API

::: hinoki.mail.Message
    options:
      show_if_no_docstring: true

::: hinoki.mail.Address

::: hinoki.mail.Attachment

::: hinoki.mail.InlineImage

::: hinoki.mail.SentMail

::: hinoki.mail.Mailer
    options:
      members: [send, asend, check, aclose, stats, outbox, clear_outbox, loaded_template]
      show_if_no_docstring: true

::: hinoki.mail.EmailModule
    options:
      members: [from_settings, mailer, templates]
      show_if_no_docstring: true

::: hinoki.mail.EmailError

::: hinoki.mail.EmailErrorKind

::: hinoki.mail.Layout
    options:
      members: [file, from_toml, load]
      show_if_no_docstring: true

::: hinoki.mail.Template
    options:
      members: [file, from_toml, render, message]
      show_if_no_docstring: true

::: hinoki.mail.TemplateBase
    options:
      members: [path, loaded, locales, load, compiled]
      show_if_no_docstring: true

::: hinoki.mail.TemplateError

::: hinoki.mail.TemplateReason

::: hinoki.mail.TemplateProblem

::: hinoki.mail.RenderedTemplate

::: hinoki.mail.Context

::: hinoki.mail.Value

::: hinoki.mail.send

::: hinoki.mail.asend

::: hinoki.mail.use

## Durable queue

::: hinoki.mailqueue.EmailQueue
    options:
      members: [aenqueue, enqueue, aget, astats, adead, arequeue, apurge, retry_at]
      show_if_no_docstring: true

::: hinoki.mailqueue.EmailQueueWorker
    options:
      members: [run, run_once, stats]
      show_if_no_docstring: true

::: hinoki.mailqueue.EmailQueueModule

::: hinoki.mailqueue.QueuedMail

::: hinoki.mailqueue.QueueStats

::: hinoki.mailqueue.WorkerStats

::: hinoki.mailqueue.EmailQueueError

::: hinoki.mailqueue.EmailQueueFull
