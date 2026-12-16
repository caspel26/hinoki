# Core API: application, routing and HTTP

`from hinoki import Hinoki, RouteGroup, Mount, http, errors` and `from hinoki.project import manifest_routes`. Guides: [function-based APIs](../function-endpoints.md), [class-based APIs](../class-endpoints.md), [register routes](../routes.md), [errors](../errors.md).

::: hinoki.app.Hinoki
    options:
      show_if_no_docstring: true
      inherited_members: false

::: hinoki.api.API
    options:
      show_if_no_docstring: true

::: hinoki.routing.RouteGroup
    options:
      show_if_no_docstring: true

::: hinoki.routing.Includable

::: hinoki.routing.Mount
    options:
      show_if_no_docstring: true

::: hinoki.tagmeta.TagMetadata
    options:
      show_if_no_docstring: true

::: hinoki.tagmeta.ExternalDocs
    options:
      show_if_no_docstring: true

::: hinoki.routing.Route
    options:
      show_if_no_docstring: true

::: hinoki.project.manifest_routes

::: hinoki.project.manifest_events

::: hinoki.project.manifest_middleware

::: hinoki.project.manifest_rules

::: hinoki.project.manifest_email_templates

::: hinoki.project.manifest_commands

::: hinoki.project.manifest_static

`Hinoki()` loads the routes, static mounts, events, middleware, rules, email templates and commands of `hinoki.toml` by
itself; call these functions only to pass the same lists by hand.

### `hinoki.toml` keys for static files and components

| Key | Where | Meaning |
| --- | --- | --- |
| `path` | each `[[static]]` table | the URL prefix of a public [`http.Static`](#static-files) mount: a literal ASCII path that starts with `/`, does not end with one and is not `/` |
| `directory` | each `[[static]]` table | the directory it serves, relative to the directory of `hinoki.toml` (an absolute path is kept) |
| `components` | each `[[apps]]` table | the dotted name of a module that defines the app's [`ui.Component`](ui.md#hinoki.ui.Component) classes; it is imported when the application starts and by `hinoki check` |

A `[[static]]` table has exactly `path` and `directory`: another key, a missing key, a `path` declared twice or an `access` key is a `ProjectError`. The mounts are added to `[project] routes` unless `include=` is passed; see [Serve static files](../static-files.md#in-hinokitoml). The `components` value must be a dotted module name; see [Register components](../ui-components.md#register-components).
For model-backed route generation, see [Generate CRUD routes](../crud.md) and
the [CRUD API reference](crud.md).

## HTTP method decorators

Import the namespace and decorate actions: `from hinoki import http`, then `@http.get(...)`. The names are not available at the top level of `hinoki`.

::: hinoki.http.get

::: hinoki.http.post

::: hinoki.http.put

::: hinoki.http.patch

::: hinoki.http.delete

::: hinoki.http.query

## Request, response and errors

The types are available from `hinoki.http`, from `hinoki`, or from their modules `hinoki.http.request` and `hinoki.http.response`.

::: hinoki.http.request.Request
    options:
      show_if_no_docstring: true

::: hinoki.http.response.Response
    options:
      show_if_no_docstring: true

::: hinoki.http.response.set_cookie

::: hinoki.http.HTML

::: hinoki.http.Redirect

::: hinoki.http.Answer

::: hinoki.http.ResponseSpec

::: hinoki.http.Deferred

::: hinoki.http.Stream
    options:
      show_if_no_docstring: true

::: hinoki.http.EventStream
    options:
      show_if_no_docstring: true

::: hinoki.http.Event
    options:
      show_if_no_docstring: true

::: hinoki.http.File
    options:
      show_if_no_docstring: true

## Static files

Guide: [Serve static files](../static-files.md).

::: hinoki.http.Static
    options:
      show_if_no_docstring: true

::: hinoki.access.Access
    options:
      show_if_no_docstring: true

::: hinoki.errors.APIError

::: hinoki.errors.BadRequest

::: hinoki.errors.Unauthorized

::: hinoki.errors.Forbidden

::: hinoki.errors.NotFound

::: hinoki.errors.Conflict

::: hinoki.errors.TooManyRequests

::: hinoki.errors.UniqueConflict

::: hinoki.errors.ObjectNotFound

::: hinoki.errors.ErrorRegistry

## Middleware

A project-wide middleware subclasses `Middleware`; see the [middleware
guide](../middleware.md). List it in `middleware` of `[project]` in `hinoki.toml`
or pass `middleware=[...]` to `Hinoki`.

::: hinoki.http.Middleware
    options:
      show_if_no_docstring: true

::: hinoki.http.MiddlewareRequest
    options:
      show_if_no_docstring: true

::: hinoki.http.Next

::: hinoki.http.cors.Cors
    options:
      show_if_no_docstring: true

## WebSockets

The [WebSockets guide](../websockets.md) explains the handler, access policies, origins and limits.

::: hinoki.http.websocket

::: hinoki.http.WebSocket
    options:
      show_if_no_docstring: true

::: hinoki.http.WebSocketClosed

::: hinoki.http.CloseCode

## Rate limits

::: hinoki.ratelimit.RateLimitPolicy

::: hinoki.ratelimit.RateLimitContext

::: hinoki.ratelimit.RateLimit
    options:
      show_if_no_docstring: true

::: hinoki.ratelimit.DatabaseLimits

::: hinoki.ratelimit.MemoryLimits

## Idempotency

::: hinoki.idempotency.Idempotency
    options:
      show_if_no_docstring: true

::: hinoki.idempotency.IdempotencyStorage

::: hinoki.idempotency.IdempotencyRecord

::: hinoki.idempotency.DatabaseIdempotency

::: hinoki.idempotency.CacheIdempotency

::: hinoki.idempotency.MemoryIdempotency
