# Command line

Every task in a Hinoki project has a `hinoki` command. Inside a project created
by `hinoki new`, run them through `uv run`, which uses the project's locked
environment:

```sh
uv run hinoki dev
uv run hinoki check
uv run hinoki migrations apply
```

## Commands

| Group | Command | What it does | Guide |
| --- | --- | --- | --- |
| Start | `hinoki new [NAME]` | Create a project; asks for what the flags leave out (including agent files, development MCP config and a first app). | [Create a project](https://hinoki.caspel.dev/dev/new-project.md) |
| | `hinoki app create\|add\|list` | Add an app, register an existing package, list the apps. | [below](https://hinoki.caspel.dev/dev/cli.md#app) |
| | `hinoki theme new NAME --from THEME\|--blank` | Write a theme directory: a copy of a built-in or installed theme, or a blank one that extends nothing. | [below](https://hinoki.caspel.dev/dev/cli.md#theme) |
| | `hinoki dev` / `serve` | Run with reload / run for production, on Kiso or Granian; `--interface wsgi` serves a WSGI callable. | [Serve](https://hinoki.caspel.dev/dev/serving.md) |
| | `hinoki worker` | Run the persistent background job worker sharing the application's `Module` lifespan (`--queues`, `--concurrency`). | [Jobs](https://hinoki.caspel.dev/dev/jobs.md) |
| | `hinoki shell` | Python shell with the app, its settings and models, top-level `await`. | [Shell](https://hinoki.caspel.dev/dev/shell.md) |
| Inspect | `hinoki check` | Run the architecture rules and report public, host-exempt, header opt-out, untransacted and atomic-GET-with-`head=True` actions (`atomic_get_head` in JSON); `--theme PATH` checks one theme directory without a project; `--suggest` prints the mechanical fixes as a diff and `--fix` applies them. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#check) |
| | `hinoki doctor` | Environment, manifest and app diagnostics. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#doctor) |
| | `hinoki routes` | Every route with its access policy and server lane, why and how to change it; writes or checks a lane snapshot. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#routes) |
| | `hinoki events` | Every event handler in execution order, the event limits and the apps' `events` targets. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#events) |
| | `hinoki explain ID\|CODE` | An error code's meaning, fix and where it is raised, or a journaled request as a timeline; `--as-test` writes a pytest replay with synthetic values. | [Explain](https://hinoki.caspel.dev/dev/explain.md) |
| | `hinoki mail check` | Read and check every registered email template against its context. | [Email templates](https://hinoki.caspel.dev/dev/email-templates.md#checked-at-startup) |
| | `hinoki mail worker` | Deliver the durable email queue until `SIGTERM` (`--concurrency`, `--send-timeout`, `--shutdown-timeout`). | [Email queue](https://hinoki.caspel.dev/dev/email-queue.md#run-the-worker) |
| | `hinoki mail queue stats\|dead\|requeue ID` | Counts per state, dead messages, or put a dead message back. | [Email queue](https://hinoki.caspel.dev/dev/email-queue.md#observe-the-queue) |
| | `hinoki mail preview NAME` | Render one registered email template from a sample or a JSON context, without sending. | [Email templates](https://hinoki.caspel.dev/dev/email-templates.md#preview) |
| | `hinoki settings` | Effective settings and their sources, secrets redacted. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#settings) |
| | `hinoki openapi` | Print, write or diff the OpenAPI document. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#openapi) |
| | `hinoki llms` | Print, write or check the API as llms.txt Markdown for agents. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#llms) |
| | `hinoki version` | The Hinoki version; `--verbose` adds Python, platform, native core and Granian. | [Inspect](https://hinoki.caspel.dev/dev/inspect.md#version) |
| Data | `hinoki migrations plan\|status\|apply\|sql` | Plan and apply migrations for every registered app. | [below](https://hinoki.caspel.dev/dev/cli.md#migrations) |
| | `hinoki migrations adopt` | Record an existing database as an app's baseline migration; read-only on the database. | [below](https://hinoki.caspel.dev/dev/cli.md#migrations) |
| | `hinoki db introspect` | Print models for the tables of an existing database; read-only. | [below](https://hinoki.caspel.dev/dev/cli.md#db) |
| | `hinoki db reencrypt` | Move encrypted columns and lookup hashes to the first keys. | [below](https://hinoki.caspel.dev/dev/cli.md#db) |
| | `hinoki admin create-superuser\|set-password\|mfa-reencrypt\|mfa-reset` | Manage admin users and their second factor from the terminal. | [below](https://hinoki.caspel.dev/dev/cli.md#admin) |
| Integrate | `hinoki import openapi SPEC` | Generate a route package from an OpenAPI JSON document; handlers raise `NotImplementedError`. | [Import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md) |
| | `hinoki parity run\|init` | Send one request catalogue to two servers and compare status, headers and body; write a starter catalogue from OpenAPI. | [Compare two servers](https://hinoki.caspel.dev/dev/parity.md) |
| | `hinoki diff-contract REF CAND` | Compare two OpenAPI documents (file, URL or `module:app`) and optionally live GET answers; exit 1 on unapproved differences. | [Diff two contracts](https://hinoki.caspel.dev/dev/diff-contract.md) |
| | `hinoki mcp` | Serve project context to an AI agent over MCP. | [below](https://hinoki.caspel.dev/dev/cli.md#mcp) |
| | `hinoki skills list\|install` | Write the optional agent skills. | [below](https://hinoki.caspel.dev/dev/cli.md#skills) |
| | `hinoki manage [COMMAND]` | Run a command your application defines. | [below](https://hinoki.caspel.dev/dev/cli.md#manage) |
| | `hinoki completion SHELL` | Print a completion script. | [below](https://hinoki.caspel.dev/dev/cli.md#help-and-completion) |

## Targets and short commands

In a project, `hinoki.toml` names the application (`[project] application`), so
commands take no target: `hinoki dev`, `hinoki check`, `hinoki routes`.

To use another application, pass a target, `module:attribute`, imported from
the current directory: `hinoki dev notes.main:app`. A function that returns an
application (`module:create_app`) is also accepted, and `hinoki settings` also
accepts a settings class.

When a target does not import, run the command from the project root (where
`hinoki.toml` is), check that the packages have `__init__.py` files and that the
attribute name is right. The commands report
`error: cannot load notes.main:ap: ...` and exit with a non-zero status.

### Help and completion {#help-and-completion}

`hinoki --help` lists the commands in groups (Start, Inspect, Data, Integrate); `hinoki COMMAND --help` shows one command's options. A mistyped command or migrations action gets a suggestion:

```text
hinoki: error: argument <command>: invalid choice: 'chek' (choose from 'check', ...)
  did you mean 'check'?
```

The completion script is generated from the real parser, so it follows the commands and options of the installed version:

```sh
eval "$(hinoki completion bash)"     # in ~/.bashrc
eval "$(hinoki completion zsh)"      # in ~/.zshrc, after compinit
hinoki completion fish | source      # in ~/.config/fish/config.fish
```

It completes command, subcommand and option names; it does not complete option values or project-specific names such as apps.

### Terminal output

On a colour terminal, `doctor`, `check` and `routes` print a coloured report: a status glyph per check (`✔` ok, `▲` warning, `✘` failed or violated, `?` unverifiable, `–` skipped or waived) with the fix on its own line, and routes with coloured methods. The `check` summary is green only when the exit code is `0`. When output is piped or redirected, or with `NO_COLOR` or `TERM=dumb`, the text is plain and unchanged, and `--format json` is never styled.

## `app` {#app}

The generated `hinoki.toml` registers no app unless `hinoki new` created one (the last question in a terminal, or `--app NAME`): the project package keeps `main.py`, settings, rules and the health route, and models live in apps. It lists the generated rules in `[project] rules = ["NAME.rules:project_rules"]`, so `main.py` passes no `rules=`. Create each one with:

```sh
uv run hinoki app create billing
uv run hinoki app create gateway --no-models
```

This creates `NAME/apps/billing/{models.py,api.py,routes.py,migrations/}` (or omits `models.py` and `migrations/` with `--no-models`) and registers the app in `hinoki.toml`, printing the `Mount("/billing", billing_routes)` snippet to add to `NAME/routes.py` if the app should be served over HTTP. Cross-app foreign keys require the referencing app to list the referenced app in `requires` in `hinoki.toml`; migrations are then planned/applied in dependency order across the full app graph. The project registry is explicit: Hinoki does not scan arbitrary installed packages or run imports at install time.

Both commands report `hinoki.toml`: `hinoki new` lists it among the generated files and `app create` says it registered the app there.

`--no-models` creates an API-only app without persistence, and `--requires` (comma-separated) sets dependencies directly. `app create` writes no events module: to add one, create the module yourself and use `app add --events` or the app's `events` key (see [Events](https://hinoki.caspel.dev/dev/events.md#declaring-handlers-in-hinokitoml)). Middleware and rules are project-wide lists in the `[project]` table that you edit by hand (see [Middleware](https://hinoki.caspel.dev/dev/middleware.md#declaring-middleware-in-hinokitoml) and [Rules](https://hinoki.caspel.dev/dev/rules.md#which-rules-run)). In a terminal, `app create` asks for whatever is not given — the name and, when other apps exist, `requires` — with the same prompts, Esc-to-cancel (exit 130, nothing created) and `NO_COLOR` handling as `hinoki new`. Without a terminal or with `--no-input` it never asks: the name is required (exit 2) and the default is no `requires`.

To register a package that already exists, name its modules. Nothing is created or imported; only `hinoki.toml` changes:

```sh
uv run hinoki app add billing --models legacy.billing.models
uv run hinoki app add invoices --models legacy.invoices.models --migrations legacy.db.invoices --requires billing
uv run hinoki app add gateway --requires billing
```

`--models` is optional: omit both `--models` and `--migrations` to register an API-only app without persistence. When `--models` is given, `--migrations` defaults to the `migrations` package next to the models module (`legacy.billing.migrations`); passing `--migrations` without `--models` is rejected. `--events module:attribute` registers the app's event `Handlers`. The whole manifest is validated before it is replaced, so a duplicate name, an unknown or cyclic `--requires`, or a malformed module name leaves `hinoki.toml` untouched and exits 2. Whether the modules import is checked later, when a command such as `hinoki migrations plan` loads the app.

List the registered apps from the project root or any subdirectory:

```sh
uv run hinoki app list
uv run hinoki app list --format json
```

The text output shows each app in dependency order with its model module and migration package (or `models: none` for API-only apps), the `events` target when set, and prerequisites. JSON contains the same fields (`name`, `models`, `migrations`, `requires`, `events`) under an `apps` key. The command only reads and validates `hinoki.toml`: it does not import app modules, connect to a database or start the app. Without a manifest, it prints an error and exits 2.

## `theme` {#theme}

`hinoki theme new NAME` writes a [theme directory](https://hinoki.caspel.dev/dev/themes.md) that
`hinoki check --theme` accepts as written. Choose exactly one starting point:

```sh
uv run hinoki theme new ledger --from paper
uv run hinoki theme new plain --blank --path themes/plain
uv run hinoki check --theme ledger
```

| Option | Effect |
| --- | --- |
| `--from THEME` | copy a built-in or [installed](https://hinoki.caspel.dev/dev/themes.md#installed-themes) theme: `theme.toml` extends it and repeats its tokens, `components/` holds every built-in component (the theme's own file when it has one) under a `{# Name, contract 1: ... #}` comment listing the values it may read, and `theme.css` and `assets/` start empty |
| `--blank` | the smallest theme: `extends = "none"`, no tokens and no components, and a `theme.css` with the skip link and the visually hidden class, since Hinoki's base styles are not loaded |
| `--path PATH` | the directory to write (default `./NAME`) |

`NAME` is 1 to 40 of `a-z`, `0-9` and `-`, and not a built-in theme's name.
An existing path, an invalid name or an unknown `--from` theme exits `2` and
writes nothing. An installed theme is located, never imported.

## `admin` {#admin}

The admin's own users are managed from the admin itself, except the first one:

```sh
uv run hinoki admin create-superuser ada            # asks for the password twice, no echo
printf '%s\n' "$ADA_PASSWORD" | uv run hinoki admin set-password ada --password-stdin
uv run hinoki admin mfa-reencrypt                   # move every TOTP secret to the newest key
uv run hinoki admin mfa-reset ada                   # turn off ada's second factor, end her sessions
```

`mfa-reencrypt` and `mfa-reset` take no password and read `admin.mfa_keys` from the project application's settings (see [two-factor authentication](https://hinoki.caspel.dev/dev/admin.md#two-factor)); both are safe to run again.

A password is read from a terminal prompt or, with `--password-stdin`, from one line of standard input; it is never taken from the command line, where other users of the machine could read it, and it is never printed. Without a terminal and without the flag the command stops; with the flag on a terminal it still prompts without echo, and a line longer than a password can be is refused unread. Ctrl-C or Ctrl-D at the prompt exits with status `2`, and a refused connection is reported as such, naming the masked database and its source (status `1`), not as missing tables. The database is chosen as for `hinoki migrations`: `--database`, `HINOKI_DATABASE_URL`, the project application's installed `DatabaseModule` or `database` setting, then the project's local SQLite; the command prints it on standard error as `database: … (from …)`, and stops with status `2` when the project's application or database cannot be resolved. The user tables must exist: register and apply them first (`hinoki app add admin ...`, `hinoki migrations apply admin`, see [create the admin's tables](https://hinoki.caspel.dev/dev/admin.md#create-the-admins-tables) and [who may sign in](https://hinoki.caspel.dev/dev/admin.md#who-may-sign-in)); otherwise the command exits 1 and says so. Usernames are lower-cased; the shortest password is `admin.min_password_length` of the project application's `admin` settings (the default without a project). Exit status is `0` on success, `2` for a refused input (a taken name, a weak or mistyped password, an unknown user).

## `migrations` {#migrations}

In a project, migration modules come from `hinoki.toml`; you never pass model or
migration paths:

```sh
uv run hinoki migrations plan --check
uv run hinoki migrations plan billing --name add-invoice-index
uv run hinoki migrations status
uv run hinoki migrations apply
uv run hinoki migrations sql 0001-initial
```

`status` and `apply` cover all registered apps in dependency order. Writing a
`plan` in a multi-app project needs the app name (`plan billing`, or
`--app billing`); read-only `plan --check` and `plan --dry-run` without an app
cover every app in dependency order. `sql` searches every app; `--app` narrows
it when two apps share a migration name. `--name` is optional for a
focused plan: Hinoki derives a stable slug from the first planned table change
(for example, `create-table-notes`); pass `--name initial-notes` to override
it. All-app previews cannot use `--name`. Numbering is automatic. `apply`
initializes the configured local SQLite database when no database is configured.
In a manifest project the implicit `.hinoki/local.sqlite3` file, and a relative
SQLite path from the application's settings, are rooted beside `hinoki.toml`,
even if you run the command from a subdirectory; relative SQLite URLs given
with `--database` or `HINOKI_DATABASE_URL` remain relative to the current
working directory. Added
apps have separate migration ledger namespaces, so identical numbered
filenames do not collide; a project whose root package was
registered as an app (older scaffolds) retains its unprefixed migration keys. `apply billing` includes its declared prerequisite
apps for migration application.

`hinoki migrations adopt billing [--database URL] [--schema NAME] [--name SLUG]
[--waivers FILE] [--dry-run]` reads the live PostgreSQL or SQLite schema and
writes `0001-adopted.sql` plus its state file. The database is read-only during
adoption. A missing table or a difference without an active `HNK-DB-003` waiver
stops adoption with exit 1. `--dry-run` prints what it would write.
See [Adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database) for
a worked example.

`plan --check` fails CI (exit 1) when the models have changes that no migration
file records, and exits 2 when the database it plans for cannot be resolved; it
never connects to a database. In a project it imports the application to read
its database unless `--dialect`, `--database` or `HINOKI_DATABASE_URL` is set.
`plan --dialect {postgres,sqlite,mysql,mariadb}` selects the SQL dialect
directly offline and cannot be combined with `--database`. Migration
safety across apps, destructive changes and the ledger are explained in
[Migrations](https://hinoki.caspel.dev/dev/migrations.md).

Without a `hinoki.toml`, name the modules explicitly:

```sh
hinoki migrations --dir myapp/migrations plan --models myapp.models --name add-index --dry-run
hinoki migrations --dir myapp/migrations apply
hinoki migrations --dir myapp/migrations sql 0001-initial
```

`plan` requires `--models MODULE`; `--name` is an optional slug override and is derived from the first planned table change when omitted. `--dry-run` prints operations without writing files. Destructive operations require `--allow-destructive`. plan/status/apply target `--database`, then `HINOKI_DATABASE_URL`, then the `DatabaseModule` or `database` setting of the project's application, then the local SQLite file at `.hinoki/local.sqlite3` ([which database](https://hinoki.caspel.dev/dev/migrations.md#which-database)); `plan`, `status` and `apply` print the chosen database and its source on standard error with the credentials masked, and stop with exit 2 when the project's application or database cannot be resolved. A URL given as an argument is visible in the process list and shell history, so keep a URL containing a password in the environment. When the connection fails, the command prints `error: database: …` with a `fix:` line and exits 1; the error itself does not repeat the URL. `sql NAME` prints a migration's SQL. Use a disposable database while reviewing migrations.

On an animated terminal, `plan` and `apply` show a spinner while they work and finish with a timing line (`✔ applied   1.2s`); the commands' own output is printed unchanged before it. Piped output, `NO_COLOR`, `TERM=dumb`, `CI` and `HINOKI_ANIMATE=0` print only the commands' own output.

## `db` {#db}

```sh
hinoki db introspect --database postgresql://reader@db.internal/legacy --output legacy/models.py
hinoki db introspect --tables orgs,members
hinoki db reencrypt
```

`reencrypt [module:app]` runs [`areencrypt()`](https://hinoki.caspel.dev/dev/encryption.md#move-rows-to-a-new-key)
for every model of the project that has encrypted columns, against the
application's database and key rings, and prints how many rows each one moved.
It starts the application's modules but not its `on_startup` and `on_shutdown`
hooks. A model that fails is reported and the others still run.

| Option | Meaning | Default |
| --- | --- | --- |
| `--models MODULE` | model modules to move; repeat; required outside a project | every registered app's models |
| `--batch-size N` | rows read at a time | `500` |

It exits with 0 when every model was moved, 1 when a model failed and 2 when the
command could not start or was interrupted (run it again).

`introspect` reads the tables of a database the application did not create and
prints Hinoki models for them: `@db.table("name")`, typed columns (`varchar(N)`
as `max_length`, nullable as `| None`), `pk()`, `unique`, `@db.indexed`,
`@db.unique` groups and `foreign_key(Target, on_delete=OnDelete.…)`. It runs
`SELECT` statements only: on PostgreSQL inside a read-only transaction, on
SQLite on a file opened read-only (which is never created), and it never
creates `hinoki_migrations`. The same schema always prints the same source.

| Option | Meaning | Default |
| --- | --- | --- |
| `--database URL` | database to read; chosen as for `hinoki migrations` | `HINOKI_DATABASE_URL`, the application's database, local SQLite |
| `--tables a,b` | only these tables | all tables |
| `--schema NAME` | PostgreSQL schema | `public` |
| `--output FILE` | write the source to this file | standard output |

When the output file cannot be written (a missing directory, a directory given as
the file, no permission), `introspect` prints `error: cannot write FILE: ...` on
standard error and exits with 2; it does not create parent directories.

A database default is always kept as a `# db default: ...` comment. When the
expression and the column type form one of these exact pairs (compared after
whitespace and case normalisation, never by prefix), the field also states the
default in the application, because Hinoki writes every column and never uses
the database default:

| Column type | Database default | Rendered field |
| --- | --- | --- |
| text, `varchar(N)` | `'x'` or `'x'::text`, `::character varying` | `= "x"` |
| boolean | `true`, `false` (SQLite: `1`, `0` on a column declared boolean) | `= True`, `= False` |
| integer of any width | an integer literal of up to 18 digits (also `'5'::integer`) | `= 5` |
| `timestamptz` | `now()`, `CURRENT_TIMESTAMP`, `timezone('utc'::text, now())` | `field(default_factory=utc_now)` |
| `uuid` | `gen_random_uuid()`, `uuid_generate_v4()` | `pk(default_factory=uuid4)` or `field(default_factory=uuid4)` |

`now()` is the transaction time and `utc_now` is the time of the application
call, which is accepted for creation timestamps. `timezone('utc'::text, now())`
is not an exact equivalent: on `timestamptz` the database value follows the
session `TimeZone`, while `utc_now` is always UTC. Everything else stays a
comment only: a JSON literal such as `'{}'::jsonb`, `CURRENT_TIMESTAMP` on a
text column, a function call, an arithmetic expression, an integer of 19 digits
or more, a PostgreSQL `character(N)` default (the server reports it as
`'ab'::bpchar`, which is not mapped, while a SQLite `char(N)` default is), and
a default on any column that is part of a foreign key, whether or not the
foreign key is rendered as one. A key the database numbers (a `nextval(...)`
call, identity by default, a SQLite integer key) gets a
`# TODO: the database generates id` line, unless the key already carries a
rendered default: supply the value in the application ([models](https://hinoki.caspel.dev/dev/models.md)).

```sh
sqlite3 demo.db "CREATE TABLE orgs (id integer PRIMARY KEY,
  name varchar(50) NOT NULL UNIQUE DEFAULT 'acme',
  active boolean NOT NULL DEFAULT 1,
  created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
  plan text DEFAULT 'free', region text DEFAULT (lower('EU')))"
hinoki db introspect --database sqlite://demo.db
hinoki db introspect --database "sqlite:///$(pwd)/demo.db"
```

<!-- doctest: skip reason="fragment: db is defined outside this block" -->
```python
@db.table("orgs")
class Org(Model):
    # TODO: the database generates id; Hinoki writes every column, so supply it in the application (see docs/models.md)
    id: int = pk()
    name: str = field(max_length=50, unique=True, default="acme")  # db default: 'acme'
    active: bool = True  # db default: 1
    created_at: datetime = field(
        default_factory=utc_now
    )  # db default: CURRENT_TIMESTAMP
    plan: str | None = "free"  # db default: 'free'
    region: str | None  # db default: lower('EU')
```

What it cannot model is written as a comment in the source, never guessed:
columns of a type without a Hinoki equivalent (such as `date` or `point`),
columns the generated source cannot name (a Python keyword, a non-ASCII or
otherwise non-identifier name, `returning` or a `Model` attribute such as
`delete`, or a name the generated module reads itself, such as `str`, `field`,
`datetime` or a generated class name, which would shadow it for the lines that
follow; the comment gives the reason, and any index, unique group or foreign
key that touches the column is left out with its own comment; a model can still
declare a non-ASCII name by hand, and a table whose primary key is omitted
cannot be imported until you add one), expression and partial indexes, a foreign key to a composite key or to the table itself, and
`ON DELETE SET DEFAULT`. Views, partitioned tables, tables without a primary key
and tables with a composite primary key are skipped and listed at the top of the
file and on standard error. Integer columns of any width are rendered as `int`
(`bigint`), and `json` or `jsonb` as `JsonValue`; a PostgreSQL `json` column
also gets a comment, because filtering by value and ordering fail on it
([JSON columns](https://hinoki.caspel.dev/dev/models.md#json-columns)). PostgreSQL and SQLite are
supported; MySQL and MariaDB are refused. Exit status is `0`, `1` when the
database cannot be read and `2` for a missing SQLite file, an unknown table or
an unsupported backend.

`hinoki check --live [--database URL]` compares the project's models with the
live database and reports rule `HNK-DB-003`, one violation for each missing
table or column and each type, nullability, key, foreign key or index that
differs. A column that exists but whose type `check --live` cannot read (such as
`date`) is reported with that type, never as missing. Live columns the models do
not use are printed on standard error and do not fail the check; so are the
columns no model can declare because of their name (`note: live column
notes.delete cannot be a model field (collides with Model.delete); it is left to
the database`). A model index (`@db.indexed`, `field(index=True)`) is satisfied
by a live index on the same columns in the same order. A live one-column unique
index or the primary key also satisfies a one-column model index on that same
column, and nothing else: it does not cover a multi-column index or another
column. A missing one is reported with both remedies: plan and apply a migration
that creates it, or remove the declaration. On PostgreSQL an index with
`INCLUDE` columns is read with the included columns as part of its columns. Partial and expression indexes are not compared, and
the index messages of a table that has one say so. Extra live indexes are never
reported. The rule is [`HNK-DB-003`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-the-live-schema):
a waiver in `hinoki-rules.toml` accepts a known drift, and a rule set that lists
`Models.match_live_schema()` reports it as unverifiable without `--live`. Plain
`hinoki check` still opens no database. The same read serves the opt-in rule
[`HNK-DB-004`](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults)
(`Models.match_live_defaults()`), which `--live` never enables: list it to find
a column the database fills in with a default, an identity or a generated value,
which Hinoki never uses because it writes every column. Identity columns are
read from PostgreSQL 10 and generated columns from 12 (the query asks only for
what the server supports), SQLite generated columns from 3.26. See
[Adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database).

## `mcp` {#mcp}

```sh
uv run hinoki mcp
```

The development server uses MCP over stdio. It accepts `--rules`, repeatable `--package`, repeatable `--models`, and `--waivers` with the same target meanings as `check`. `--rules` defaults to the application's rules and `--package` to the package that contains it, as for [`hinoki check`](https://hinoki.caspel.dev/dev/inspect.md#check). `--requests PATH` names the file the `recent_requests` tool reads (default `.hinoki/requests.jsonl`; see `server.recent_requests`). `--scenarios off|read|write` controls whether `run_scenario` is registered: `read` allows GET, HEAD, OPTIONS and QUERY; `write` allows every supported method. Scenarios start the real app, run handlers and lifespan hooks, and may write data even for a GET. Keep the tool server owner-controlled and point the app at a disposable database. `--tests` registers `run_tests`, which runs pytest in a child process and returns only the failures; it executes your test code, so enable it only yourself.

The development MCP is separate from application MCP, which is mounted with `expose_as_mcp` and an explicit action allowlist. See the [development MCP guide](https://hinoki.caspel.dev/dev/dev-mcp.md) for tool inputs and results.

## `skills` {#skills}

```sh
hinoki skills list
hinoki skills install            # from a project directory
hinoki skills install --force    # replace skills that already exist
```

Agent skills are short Markdown playbooks that point an assistant at the real Hinoki tools (the development MCP and the CLI). `list` prints each skill name and description. `install` reads `hinoki.toml`, then writes `.claude/skills/<skill>/SKILL.md` for each one, with the project package name filled in; an existing file is kept and reported unless `--force` replaces it. Without a manifest it prints an error and exits `2`. `hinoki new --skills` writes the same files at creation. They are optional and never written otherwise.

| Skill | Playbook |
| --- | --- |
| `hinoki-add-endpoint` | add an action with its `Schema` types, access policy and test |
| `hinoki-fix-rule` | fix a rule diagnostic without editing the rules or waivers |
| `hinoki-review-api` | run `hinoki openapi --breaking-against` before and after a change |
| `hinoki-test-api` | exercise operations with the generated valid and invalid bodies of `hinoki.ai.samples.request_cases` |

## `manage` {#manage}

```sh
uv run hinoki manage --help
uv run hinoki manage greet Peppe
```

Commands are declared on the app with `Hinoki(commands=[...])`. Each command subclasses `hinoki.management.Command`, gives itself a lower-case name, and adds arguments through `add_arguments(parser)`. In a scaffolded project, `hinoki manage` lists commands and `hinoki manage greet Peppe` runs one; the manifest's `project.application` supplies the app target. Outside a registered project, use `hinoki manage TARGET COMMAND`. `--help` after a command shows its arguments.

```python
# app.py, with `application = "app:app"` in hinoki.toml
from argparse import ArgumentParser, Namespace

from hinoki import Hinoki
from hinoki.management import Command, CommandContext


class Greet(Command):
    name = "greet"
    help = "print a greeting"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("name", nargs="?", default="world")

    def handle(self, _context: CommandContext, args: Namespace) -> None:
        print(f"Hello, {args.name}!")


app = Hinoki(commands=[Greet])
```

The Tracker example declares a real command, `Seed`, in
[`examples/tracker/tracker/commands.py`](https://github.com/caspel26/hinoki/blob/main/examples/tracker/tracker/commands.py);
`uv run hinoki manage seed` creates a demo member from its directory, after
`uv run hinoki migrations apply`.

`handle(context, args)` may be synchronous or asynchronous. A sync handler runs on Hinoki's bounded executor. It can read `context.settings` and retrieve resources with `context.get(Type)` or `context.find(Type)`. Declare module classes in the command's `requires` tuple; Hinoki starts those modules and their dependencies for the command, then closes them before it exits. Other app modules are not started. A command with no requirements starts no app modules.

Commands run inside the project process and can modify data. Use disposable databases when developing or testing a command that writes. A handler returns `None` for success or an exit code from 0 through 255. Unknown commands and invalid arguments exit 2; a command failure exits nonzero. App settings load when Hinoki constructs the app, but module resources open only for the selected command.

## Errors and edge cases

- A mistyped command gets a suggestion (`did you mean 'check'?`) and exits 2.
- A target that does not import, or is neither an application nor a factory,
  stops the command with an `error:` line before anything runs.
- Commands that need `hinoki.toml` (`app`, `skills install`) exit 2 without one.
- Interactive prompts (`new`, `app create`) never appear without a terminal or
  with `--no-input`; Ctrl-C or Esc cancels with status 130 and writes nothing.

## See also

- [Create a project](https://hinoki.caspel.dev/dev/new-project.md)
- [Inspect an application](https://hinoki.caspel.dev/dev/inspect.md)
- [Serve an application](https://hinoki.caspel.dev/dev/serving.md)
- [Development MCP](https://hinoki.caspel.dev/dev/dev-mcp.md)
