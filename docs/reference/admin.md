---
description: API reference for the optional admin.
---

# Admin API

::: hinoki.admin.Admin
    options:
      show_if_no_docstring: true

::: hinoki.admin.ModelAdmin
    options:
      show_if_no_docstring: true

::: hinoki.admin.BulkAction

::: hinoki.admin.Choices

::: hinoki.admin.Inline

::: hinoki.admin.ActionForm

::: hinoki.admin.ActionOutcome

::: hinoki.admin.RowIssue

::: hinoki.admin.StreamDownload

::: hinoki.admin.spreadsheet_text

::: hinoki.admin.HistorySource
    options:
      show_if_no_docstring: true

::: hinoki.admin.Theme

::: hinoki.admin.Avatar

::: hinoki.admin.Badge

::: hinoki.admin.Tab

::: hinoki.admin.Filter

::: hinoki.admin.Fieldset

::: hinoki.admin.Extra

::: hinoki.admin.Refusal

::: hinoki.admin.Event

::: hinoki.admin.Link

::: hinoki.admin.Stat

::: hinoki.admin.Page

::: hinoki.admin.PageRequest

::: hinoki.admin.ActionRequest

::: hinoki.admin.Confirmation

::: hinoki.admin.ConfirmContext

::: hinoki.admin.ActionButton

::: hinoki.admin.AuditEntry

::: hinoki.admin.Download

::: hinoki.admin.Redirect

`Block` is the base class of every page block (`Section`, `Text`, `Notice`, `Table`, `Details`, `Stats`, `Chart`, `Link`, `Form`, `ActionButton` and any [`ui.Component`](ui.md#hinoki.ui.Component)); annotate a block function that returns several blocks as `tuple[Block, ...]`. It is the class `hinoki.ui.Block`, and the read-only blocks are the classes of [`hinoki.ui`](ui.md).

::: hinoki.admin.Section

::: hinoki.admin.Text

::: hinoki.admin.Notice

::: hinoki.admin.Table

::: hinoki.admin.Details

::: hinoki.admin.DetailPage

::: hinoki.admin.Stats

::: hinoki.admin.Form

::: hinoki.admin.FormError

::: hinoki.admin.THEMES

::: hinoki.admin.action

::: hinoki.admin.Tone

::: hinoki.admin.users.limits.LoginWindow
    options:
      show_if_no_docstring: true

::: hinoki.admin.users.limits.DatabaseLoginWindow
    options:
      show_if_no_docstring: true

::: hinoki.admin.users.mfa.AdminMfaService
    options:
      show_if_no_docstring: true

::: hinoki.mfakeys.KeyRing
    options:
      show_if_no_docstring: true
