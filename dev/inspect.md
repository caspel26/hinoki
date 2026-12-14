# Inspect an application

These commands load the application, report and exit. None of them serves
requests, opens a database or writes files, except `openapi --output` and
`check --live` (see [below](https://hinoki.caspel.dev/dev/inspect.md#check)):

```sh
uv run hinoki doctor
uv run hinoki routes
```

Each accepts `--format json` for scripts. On a colour terminal the reports use
`✔` ok, `▲` warning, `✘` failed and `–` skipped; piped output, `NO_COLOR` and
`TERM=dumb` give plain text.

## Diagnose a project with `doctor` {#doctor}

```sh
uv run hinoki doctor
uv run hinoki doctor --format json
uv run hinoki doctor --action GET:/notes
```

With no target, `doctor` uses `project.application` from `hinoki.toml`. If there
is no manifest or default target, it reports environment checks and marks app
checks as skipped. An explicit `TARGET` names another app (`module:app`).
Loading it imports your Python code, so module-level code may have its
own side effects. Hinoki does not start app or module lifespans, run hooks,
start a server, run architecture rules, connect to a database, or write files.

Pass `--action METHOD:/path` to inspect a single action in one view: its
effective `access` policy (including whether it was inherited from an `API` class
or `RouteGroup`), `Access(user=...)` resolver and `user_timing`, `atomic` (and
any `db.NoTransaction` reason), `head`, `cors`, `idempotent`, `rate_limit`,
route `middleware` count, `tags`, `errors`, `renderers`, probe opt-outs
(`check_host`, `security_headers`, `request_id`), generated CRUD metadata
(`RowScope`, `owner`, `CrudErrors`), and its execution lane with a plain-language
explanation. With `--format json`, `--action` emits
`{"schema_version": 1, "action": {...}}`.

The report covers manifest validity, Python/native extension and optional
Granian availability, route registration, configured typed settings, and
in-memory OpenAPI generation. An app with no settings object reports that
check as skipped; a custom non-`Settings` object is a warning. JSON output has
`schema_version: 1` and stable check IDs. Settings values are not included.
When the application cannot be loaded, the finding names the exception class;
for a Hinoki declaration error with no chained cause (for example a missing
admin secret) it also shows the message, on one line and truncated. Other
exception messages are not included. Exit status is `0` when no
diagnostic failed, `1` for invalid manifest or app diagnostics, and `2` when a
requested target cannot be loaded. Warnings and skipped checks remain visible.

`application.lanes` summarizes the HTTP routes by Kiso execution lane. For
example, `hinoki doctor --format json` reports an `ok` check with the number
of routes on the native and Python lanes, including separate counts for native
CRUD, driven handlers, and driven handlers that start in a task. Run
`hinoki routes --lanes` to see the decision for each route.

`application.admin_scope` warns when a `Model` exposed with a `RowScope` in
`crud(...)` is also registered in `hinoki.admin` without a `ModelAdmin.scope`
or a custom `queryset()` override, so multi-tenant row boundaries are not
silently omitted in the admin.

Database connectivity and applied migration state are intentionally separate:
use [`hinoki migrations status`](https://hinoki.caspel.dev/dev/migrations.md) for the live ledger and
[`hinoki migrations plan --check`](https://hinoki.caspel.dev/dev/migrations.md#check-migration-drift) for
model-to-file drift.

## Check the rules with `check` {#check}

```sh
uv run hinoki check
uv run hinoki check --phase static
```

| Option | Effect | Default |
| --- | --- | --- |
| `--theme PATH` | check only the theme directory at `PATH`, with the themes it extends; no project or application is read | off |
| `--rules MODULE:ATTRIBUTE` | the `RuleSet` to run | the application's own rules: `Hinoki(rules=...)`, else the `[project] rules` of `hinoki.toml` ([which rules run](https://hinoki.caspel.dev/dev/rules.md#which-rules-run)) |
| `--package PACKAGE` | package for the static import checks; repeat for several | the package that contains the target |
| `--phase startup\|static` | run one phase | both |
| `--waivers PATH` | waiver file; must exist | the app's `waivers=`, else `hinoki-rules.toml` at the project root ([which file](https://hinoki.caspel.dev/dev/rules.md#which-waiver-file)) |
| `--format text\|json` | human or versioned JSON output | `text` |
| `--allow-effects` | also run checks declared effectful (files, network, database) | off |
| `--live` | also compare the models with the live database for rule `HNK-DB-003` (opens a read-only connection; enables the rule when the rule set does not list it) | off |
| `--database URL` | database for `--live`; else `HINOKI_DATABASE_URL`, the application's database setting, then local SQLite | see [which database](https://hinoki.caspel.dev/dev/migrations.md#which-database) |
| `--lanes-against SNAPSHOT` | warn about a route that left the native lane since this [lane snapshot](https://hinoki.caspel.dev/dev/inspect.md#lane-snapshot) | off |
| `--suggest` | print the [mechanical fixes](https://hinoki.caspel.dev/dev/inspect.md#check-fixes) as a unified diff and change nothing; the exit status is the one `check` would give | off |
| `--fix` | apply the same fixes to the source files (cannot be combined with `--suggest`) | off |

Before the rules run, `check` loads and checks the application's `ui.Component` classes and composes the templates as startup does: the configured theme (`[ui] theme`) and the app's templates directory (`[ui] templates` in `hinoki.toml`) with the built-in components, and each included admin and page renderer with its own theme and override directory. Every template problem found is an `error:` line with its file, line and column, followed by the source line and a caret, and the exit status is `2` ([page templates](https://hinoki.caspel.dev/dev/templates.md#checked-at-startup)).

`check --theme PATH` checks one [theme directory](https://hinoki.caspel.dev/dev/themes.md) without a project: its `theme.toml`, stylesheets, assets and components, and the themes it extends. Paths are shown relative to the theme:

```text
error: theme ledger: components/AdminSidebar.html:2:11: 'taglin' is not a value of AdminSidebar (contract 1); did you mean 'tagline'?
    2 | <small>{{ taglin }}</small></nav>
      |           ^
```

A manifest key, a token value and a stylesheet problem (`@import`, a cross-origin URL, a missing asset) name their line the same way. A token the manifest sets that neither Hinoki nor the theme's CSS reads is a `warning:`, which keeps exit status `0`; a clean theme prints `theme NAME: no problems`.

`check --live` is the one option that opens a database: it only reads the tables
the models name, a missing SQLite file is an error and never created, and the
live columns no model uses are listed on standard error without failing
([`HNK-DB-003`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-the-live-schema)); the same read serves
`HNK-DB-004` when the rule set lists it
([live defaults](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults)). Without `--live`, `check`
opens nothing.

When the application passes a [profile](https://hinoki.caspel.dev/dev/migrating-from-django-ninja.md#the-profile)
(`Hinoki(profile=...)`), `check` also prints a `Profile NAME:` section that lists
every effect with its level (`app` or `declaration`), where its value comes from
(`profile`, `argument` for an explicit `Hinoki(...)` argument that replaced it,
or `removed` by `Profile.without`) and the value. The JSON report gains a
`"profile"` object (`{"name", "effects": [{"id", "field", "level", "value",
"origin"}]}`) only in that case; an application without a profile prints the same
output as before.

Actions declared [`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host) are listed after
the public ones, and then those declared
[`security_headers=False` or `request_id=False`](https://hinoki.caspel.dev/dev/web-security.md#route-header-opt-out)
(the JSON key `header_optouts` appears only when there is one). From the application in that section (here with the module path
`probes.main:create_app`):

```text
Host-exempt actions:
  GET /health (probes.main.health)
  GET /internal/live (probes.main.live)
```

The JSON report gains `"host_exempt": [{"method", "path", "handler"}]` only when
there is such an action; an application without one prints the same output as
before.

An action with the header opt-outs is listed the same way, for example `GET /health
(probes.main.health): no security headers, no request id`, under `Header opt-outs:`;
the JSON entries are `{"method", "path", "handler", "security_headers",
"request_id"}`. When no rule of the check is
[`HNK-SEC-001`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-security-headers-and-request-id), standard
error also carries a note that names the rule with the listed handlers in
`except_`, so the opt-outs can be accepted explicitly and new ones are reported:

```text
note: 1 action(s) turn off security headers or the request id and no rule enforces them; add rules.Actions.require_security_headers(except_=['probes.main.health']) (HNK-SEC-001) to accept these and report new ones
```

A `GET` action declared with `atomic=True` or `atomic=db.NoTransaction(...)` that
explicitly sets `head=True` (see [turn off `HEAD`](https://hinoki.caspel.dev/dev/endpoints.md#turn-off-head)) is
listed under `Atomic GET actions answering HEAD:`, and the JSON report gains
`"atomic_get_head": [{"method", "path", "handler"}]` only when at least one such
action exists; an application without one prints the same output as before.

With `--lanes-against`, a route that moved from the native lane to the Python
lane is printed under `Lane changes:` (the JSON key `lane_changes` appears only
when there is a change). A lane change never changes the exit status, but an
unreadable snapshot, or an application with no native lane, exits `2`; see
[the lane snapshot](https://hinoki.caspel.dev/dev/inspect.md#lane-snapshot).

### Mechanical fixes {#check-fixes}

`check --suggest` prints the fixes that cannot change behaviour as a unified diff
and writes nothing; `check --fix` applies them, and only with that flag. Today one
rule has such a fix: [`HNK-DB-001`](https://hinoki.caspel.dev/dev/rules.md) pins the model's current derived
table name with a `table=` class keyword, so the physical table keeps its name.
Every other rule asks for a decision (a policy, a transaction, a return type, an
index that needs a migration), and waivers are never edited.

```sh
uv run hinoki check --suggest
```

```diff
--- a/blog/models.py
+++ b/blog/models.py
@@ -1,6 +1,6 @@
 from hinoki.orm import Model, field


-class Note(Model):
+class Note(Model, table="blog_notes"):
     id: int = field(primary_key=True)
     title: str = field(max_length=40)
```

A fix is refused, with a `not fixed:` line on standard error, when the class is not
found exactly once, its header has a starred argument, or the file changed since the
rules ran; the rest still apply, and the exit status stays `1` while a violation
remains. A second `--fix` finds nothing to change. With `--format json` the diff goes
to standard error so the report stays valid JSON.

Exit status is `0` when no rule fails, `1` for violations and `2` when the target
or the checks cannot run. An application with no rules passes with `0 rule(s)` and
a warning on standard error, since nothing was checked. What each rule checks, and
how to read and waive a result, is in [Rules](https://hinoki.caspel.dev/dev/rules.md).

## List routes with `routes` {#routes}

```sh
uv run hinoki routes
```

From `examples/tracker`:

```text
GET     /activity                  MemberTokens[tracker:use] tracker.apps.activity.api.Feed.list
GET     /activity/{item_id}        MemberTokens[tracker:use] tracker.apps.activity.api.Feed.retrieve
GET     /health                    public                    tracker.routes.health
GET     /members/me                MemberTokens[tracker:use] tracker.apps.members.api.me
GET     /tasks                     MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.list
POST    /tasks                     MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.create
DELETE  /tasks/{item_id}           MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.delete
GET     /tasks/{item_id}           MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.retrieve
POST    /tasks/{item_id}/complete  MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.complete
```

Each row is method, path, access (the provider and its permissions, or `public`)
and handler, sorted by path. The handler is the action's rule subject, the name
that `except_` and waivers match: an action of an `API` class is named after the
class it is mounted on, even when it inherits the method. `--path` keeps paths
that start with the prefix, `--method` one method; no match prints
`no routes match` and exits 1:

```sh
uv run hinoki routes --path /tasks --method GET
```

```text
GET     /tasks            MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.list
GET     /tasks/{item_id}  MemberTokens[tracker:use] tracker.apps.tasks.api.Tasks.retrieve
```

A row ends with `any host` when the action is declared
[`check_host=False`](https://hinoki.caspel.dev/dev/web-security.md#check_host):

```sh
uv run hinoki routes probes.main:create_app
```

```text
GET     /health         public                   probes.main.health  any host
GET     /internal/live  public                   probes.main.live  any host
GET     /items          public                   probes.main.items
```

An action declared `security_headers=False` or `request_id=False` also ends with
`no security headers` or `no request id`.

`--lanes` adds, per route, whether [Kiso](https://hinoki.caspel.dev/dev/kiso.md#the-native-handler-lane) runs
the handler natively (`native`) or through the Python pipeline (`python`), with
the reason code. Under a route that is on the Python lane, `why` says what keeps
it there and `fix` what would change that, or that nothing does. From a project
with five handwritten routes:

```text
GET     /locked/{note_id}  public                   laneapp.locked  [python: proof_queryset_step]
    why: laneapp.py:23: the handler uses a query step the lane does not run (for_update is not a native query step)
    fix: use a listed step; `for_update` runs on the Python lane only
GET     /notes/{note_id}   public                   laneapp.read  [native: native_dispatch]
GET     /ping              public                   laneapp.ping  [native: native_dispatch]
GET     /plain             public                   laneapp.plain  [python: sync_handler]
    why: a plain `def` handler runs on the executor
    fix: make it `async def` and await only ORM calls on a `Model`
GET     /req               public                   laneapp.with_request  [python: takes_request]
    why: the handler takes the `Request`
    fix: read what you need through typed parameters and drop `Request`
```

A handler that is on the lane but whose guard (an authentication provider or rate
limit policy with an `async def` hook that cannot be proven) starts each request in
an asyncio task shows `why` and `fix` too, with the code `guard_needs_task`. A
generated CRUD route that the native plan refuses shows the plan's reason first
(for example `unordered` or `crud_validation_errors`). With `server.native_dispatch`
set to `false` no handler is driven by the lane and every handler route shows
`native_dispatch_off`. The report is a prediction made without a database or a
running server: it describes what `hinoki serve` selects at worker startup, not a
plan Rust later disarms.

The access log's `lane` field means something narrower: a request
for a `native` route here still logs `python` unless Rust runs a generated CRUD
plan for it. JSON always has `method`, `path`, `handler`, `access`,
`public_reason`, `status`, `atomic`, `tags`, `inherited`, `check_host`,
`security_headers`, `request_id`, `lane`, `lane_reason`, `lane_mode` and
`lane_blockers`. `lane_reason` is the code of the first blocker (`native_dispatch`
for a handler the lane drives, `eligible` for a generated CRUD plan), and
`lane_mode` is one of `crud` (Rust runs the SQL), `driven` (the handler runs
without an asyncio task), `driven_in_task` (on the lane, started in a task),
`rust_inputs` (Rust binds the inputs, the handler runs in a task), `static` (an
[`http.Static`](https://hinoki.caspel.dev/dev/static-files.md) mount: Rust answers a public one whole, and
looks the file up when Python runs the route) and `pipeline` (the full Python
pipeline). Each `lane_blockers` entry has `code`, `detail`,
`location` (`path:line` for a handler the lane could not prove, relative to the
working directory), `text` and `fix`; the proof lists at most five. `inherited` lists the options the action took from the default of
its [class](https://hinoki.caspel.dev/dev/class-endpoints.md#class-defaults-and-overrides) or
[group](https://hinoki.caspel.dev/dev/function-endpoints.md#group-defaults-and-overrides) (for example
`["access", "atomic", "errors"]`); the text listing is unchanged.

### Lane snapshot {#lane-snapshot}

A route can move from the native lane to the Python lane with an unremarkable
edit (a `Field(...)` on a query parameter, a plain `def`): the answers stay the
same and only latency changes. A lane snapshot is a file you choose to keep that
makes it visible. Nothing is written or read unless you give a path.

```sh
uv run hinoki routes --output lanes.json
uv run hinoki routes --check lanes.json
uv run hinoki check --lanes-against lanes.json
```

`--output FILE` writes the snapshot (sorted keys, so the same application gives
the same bytes) and prints nothing. It records the server, the
`native_dispatch` setting, the database dialect and, per `METHOD path`, the
`lane`, `lane_mode` and handler, never explanation text:

```json
{
  "dialect": null,
  "native_dispatch": true,
  "routes": {
    "GET /ping": {
      "handler": "laneapp.ping",
      "lane": "native",
      "mode": "driven"
    }
  },
  "schema_version": 1,
  "server": "kiso"
}
```

`--check FILE` compares the application with it. After `ping` became a plain
`def`:

```text
warning: GET /ping: driven -> rust_inputs, sync_handler: a plain `def` handler runs on the executor; fix: make it `async def` and await only ORM calls on a `Model`
```

It exits `1` when a route got worse (left the native lane, stopped being a CRUD
plan, or started needing a task), `0` otherwise, and `2` when the file is missing,
is not valid JSON, has another `schema_version` or lacks a field it records. A route that improved, a new
route and a removed one are `note:` lines and do not fail. `hinoki check
--lanes-against FILE` prints the same lines under `Lane changes:`; a lane change
never changes its exit status, while a missing or invalid snapshot, or an
application with no native lane, exits `2`. If the snapshot was taken with another `native_dispatch` setting, or
for another database dialect, one note says so and the lanes it cannot compare
(all of them, or the generated CRUD ones) are skipped. `--output` and `--check`
exclude each other and ignore `--path` and `--method`.

Lanes belong to the Rust server, so an application set to `server.server =
"granian"` or `interface = "wsgi"` is refused with exit `2` instead of recording
a lane it does not have. The file is yours to commit or to ignore; Hinoki
never creates one.

## List event handlers with `events` {#events}

```sh
uv run hinoki events
uv run hinoki events notes.main:app --format json
```

Prints each registered [event handler](https://hinoki.caspel.dev/dev/events.md#seeing-what-is-registered) in
execution order (event, phase, collection, `async` or `sync`, handler), the
`events` limits, and the `events` target each app declares in `hinoki.toml`.
`--format json` has `handlers`, `limits` and `apps`. It reads the application
and the manifest only; an unloadable target exits 2.

## Export the OpenAPI document with `openapi` {#openapi}

```sh
uv run hinoki openapi --output openapi.json
uv run hinoki openapi --check openapi.json
uv run hinoki openapi --breaking-against openapi-baseline.json
```

The command builds the app without serving it or opening a database; it works even when `openapi_url` is disabled. With no file option it prints deterministic JSON (sorted keys, two-space indentation and a trailing newline). `--output FILE` writes those bytes. `--check FILE` compares parsed JSON, so formatting differences do not count as drift. Exit status is `0` when the file matches or is written, `1` when its JSON differs, and `2` when the target cannot load or the check file is missing or invalid JSON. `--output` and `--check` cannot be used together.

`--breaking-against BASELINE` compares the generated document with an earlier OpenAPI JSON file (the released version) and prints one `breaking: …` line per change that would break an existing client.

Reported: a removed operation or success response, new or newly required request input (a parameter that becomes required, a required request body where there was none), a removed response property or JSON body, a changed type (parameters included), a changed type, and a request enum that narrows or a response enum that widens. Additions are compatible and are not reported. Exit status is `0` when nothing breaks, `1` when something does, and `2` when the target cannot load or the baseline is missing or not a JSON object. It cannot be combined with `--output` or `--check`. The comparison reads the documents only; it does not check behavior that an OpenAPI document does not describe.

Run `--check` in CI to catch an OpenAPI document that drifted from the code, and
`--breaking-against` with the last released document before a release. See
[OpenAPI](https://hinoki.caspel.dev/dev/openapi.md) for what the document contains.

## Render llms.txt with `llms` {#llms}

```sh
uv run hinoki llms
uv run hinoki llms --output llms.txt
uv run hinoki llms --check llms.txt
```

Renders the application's OpenAPI document as an [llms.txt](https://hinoki.caspel.dev/dev/openapi.md#llms) Markdown text: a title, the version, then the operations grouped by first tag with their summary, deprecation, security scheme names and request and response components. Like `openapi`, it builds the app without serving it or opening a database and works when `openapi_url` is disabled; an action with `include_in_schema=False` is not listed. With no file option it prints the text; `--output FILE` writes the same text as UTF-8 with LF line endings on every platform, and `--check FILE` compares it exactly, except that a CRLF line ending in the file (a Windows checkout with `autocrlf`) counts as LF. Exit status is `0` when the file matches or is written, `1` when it differs, and `2` when the target cannot load or the check file is missing or unreadable, or the output cannot be written. `--output` and `--check` cannot be used together.

## Show settings with `settings` {#settings}

```sh
uv run hinoki settings
uv run hinoki settings --format json
uv run hinoki settings --example
```

The target is an application with typed settings or a settings class
(`notes.settings:ProjectSettings`). Each value is shown with where it came from;
`settings.Secret` values are redacted. `--prefix`, `--dotenv` and `--toml`
replace the sources the class declares. `--example` prints a `.env.example` with
defaults and types, leaving required fields blank and commenting out optional
values with no printable default (secrets, unset values). See
[Settings](https://hinoki.caspel.dev/dev/settings.md#see-what-is-in-effect).

## Report versions with `version` {#version}

```sh
uv run hinoki version --verbose
```

The default prints `hinoki X.Y.Z`. `--verbose` adds the Python version, platform, native extension path and Granian version; Granian is reported as `not installed` when its optional package is absent. Use `--format json` for machine-readable output. Details the binding does not expose, including its bundled SQLite library version, are omitted rather than inferred.

## Errors and edge cases

- A target that does not import prints an `error:` line with the import failure
  (`error: cannot load TARGET: …` for `routes` and `openapi`) and exits
  non-zero (2 for `check`, `routes` and `openapi`).
- Importing the target runs your module-level code; keep import-time
  side effects out of it.
- `openapi` options `--output`, `--check` and `--breaking-against` exclude each
  other.
- `doctor` without `hinoki.toml` still checks the environment and marks the
  application checks skipped.

## See also

- [Rules](https://hinoki.caspel.dev/dev/rules.md)
- [OpenAPI](https://hinoki.caspel.dev/dev/openapi.md)
- [Troubleshooting](https://hinoki.caspel.dev/dev/troubleshooting.md)
- [Command line](https://hinoki.caspel.dev/dev/cli.md)
