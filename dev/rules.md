# Check architecture with rules

Rules are typed promises about your application: "every private action names a
policy", "writes are atomic", "no response leaks `password_hash`". Each one is a
Python object with a stable ID, deterministic behaviour and an exact fix line.
They are optional, and a project created with `hinoki new` starts with them on:

```python
# notes/rules.py
"""The project's rules. Weaken them only with the owner's decision (see hinoki-rules.toml)."""

from hinoki import rules

project_rules = rules.RuleSet(
    # Anything not public on purpose names an access policy, and the policy names permissions.
    rules.Actions.require_access(match="notes.*", except_=["notes.api.health"]),
    rules.Actions.require_permissions(match="notes.*", except_=["notes.api.health"]),
    # Responses are concrete Schema types and lists are paginated.
    rules.Actions.forbid_model_responses(match="notes.*"),
    rules.Actions.require_return_type(match="notes.*"),
    rules.Actions.require_pagination(match="notes.*"),
    # Writes run in a transaction that rolls back before errors become HTTP.
    rules.Transactions.require_atomic(),
    # Secrets never reach a client, and request text is bounded.
    rules.Schemas.forbid_exposure("password_hash", "password", "token"),
    rules.Schemas.require_string_limits(),
    # Turn these on with your first model (a model rule that matches no model
    # fails the check): tables are pinned and foreign keys are indexed.
    # rules.Models.require_explicit_table(match="notes.*"),
    # rules.Models.require_foreign_key_index(match="notes.*"),
)
```

`hinoki.toml` lists the set under `[project]`, and `Hinoki()` loads it (see
[which rules run](https://hinoki.caspel.dev/dev/rules.md#which-rules-run)):

```toml
[project]
application = "notes.main:app"
rules = ["notes.rules:project_rules"]
```

Check it at any time:

```sh
hinoki check
```

## The sixteen rules

Access checks include WebSocket handshakes. A route can protect every accepted subprotocol individually or declare a route policy. The permissions rule checks both levels. For example, `@http.websocket("/news", access=Public("announcements"))` appears in the public action report as `WEBSOCKET /news`. The string limit and exposure rules check the declared `message=` and `reply=` schemas respectively. HTTP return, transaction, pagination, error and header rules apply only to HTTP actions.

| ID | Rule | Phase | Checks |
| --- | --- | --- | --- |
| `HNK-ACC-001` | `rules.Actions.require_access(match="*", except_=())` | startup | every matching action names an `Access` policy or is declared `access=Public("reason")` (public by default is the common hole); `hinoki check` lists the public actions with their reasons |
| `HNK-ACC-002` | `rules.Actions.require_permissions(match="*", except_=())` | startup | an action with an `Access` policy names at least one permission, so "any authenticated caller" is never implicit |
| `HNK-API-001` | `rules.Actions.forbid_model_responses(match="*", except_=())` | startup | no action returns a `Model` (or a list or page of them): responses are `Schema` classes |
| `HNK-API-002` | `rules.Actions.require_return_type(match="*", except_=())` | startup | every action annotates a concrete return type (not missing, `Any` or `object`; `None` is fine for a `204`) |
| `HNK-API-003` | `rules.Actions.require_pagination(match="*", except_=())` | startup | a `GET` action never returns a plain `list[...]` (alone or in a union): it returns a `Page` |
| `HNK-API-004` | `rules.Actions.require_consistent_errors()` | startup | every error code declared in `errors=(...)` across all actions has one status and one `details_schema`; the diagnostic names both classes and routes (opt-in, see [below](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-consistent-error-codes)) |
| `HNK-SEC-001` | `rules.Actions.require_security_headers(match="*", except_=())` | startup | matching actions keep response security headers and request id enabled (no `security_headers=False`, `request_id=False`, `Mount(..., excluded_security_headers=...)`, `SecuritySettings.excluded_headers`, `SecuritySettings.frame_options=None`, or `SecuritySettings.status_exclusions`); default settings produce no findings (listed by `hinoki new`, opt-in for other projects, see [below](https://hinoki.caspel.dev/dev/rules.md#security-headers-and-request-id)) |
| `HNK-TXN-001` | `rules.Transactions.require_atomic(methods=("POST", "PUT", "PATCH", "DELETE"), match="*", except_=())` | startup | state-changing actions are atomic: they declare `atomic=True`, or take it from their `RouteGroup` or `API` class (the effective value is checked), or state why not with [`atomic=db.NoTransaction("reason")`](https://hinoki.caspel.dev/dev/transactions.md#hold-no-transaction-on-purpose), which `hinoki check` lists |
| `HNK-SCH-001` | `rules.Schemas.forbid_exposure(*fields)` | startup | the named fields never appear in a response `Schema`: nested, in a subclass, in a union variant, as a field, an alias or a computed field; an action returning an arbitrary `dict` is reported as unverifiable (`hinoki.schema.JsonObject` and `dict[str, JsonValue]` are accepted as explicit dynamic JSON object returns) |
| `HNK-SCH-002` | `rules.Schemas.require_string_limits()` | startup | every text field a client sends (nested, in containers, `dict` values and union variants included) has `max_length` or `one_of`; `Enum` and `Literal` fields pass |
| `HNK-DB-001` | `rules.Models.require_explicit_table(match="*")` | startup | matching models pin their table with `@db.table(...)` or `table=`, so renaming the class cannot rename the table |
| `HNK-DB-002` | `rules.Models.require_foreign_key_index(match="*")` | startup | every foreign-key column leads an index, a primary key or a unique constraint |
| `HNK-DB-003` | `rules.Models.match_live_schema(match="*")` | static | the live database has what the matching models need: every table, column, type, nullability, key, foreign key and index (opt-in, needs `hinoki check --live`, see [below](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-the-live-schema)) |
| `HNK-DB-004` | `rules.Models.match_live_defaults(match="*")` | static | the live database does not rely on a default or a generated value Hinoki never uses: it writes every column on every insert (opt-in, needs `hinoki check --live`, see [below](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-live-defaults)) |
| `HNK-MAIL-001` | `EmailTemplatesMatch()` | static | every registered [email template](https://hinoki.caspel.dev/dev/email-templates.md) loads and matches its context `Schema` (opt-in, see [below](https://hinoki.caspel.dev/dev/rules.md#an-opt-in-rule-email-templates)) |
| `HNK-IMP-001` | `rules.Imports.forbid(source, target)` | static | modules under `source` never import `target`, read from the source files; dynamic imports are reported, not ignored |

Every built-in rule has severity `error`. `HNK-API-002` matters most for actions
with `validate_response=False`: any other action with an unusable return
annotation already stops the app. `HNK-TXN-001` does not check the admin's own
routes, which open their own short transactions.

## An opt-in rule: consistent error codes

`Actions.require_consistent_errors()` (`HNK-API-004`, phase `startup`) runs only when you put it in your `RuleSet`. A client sees one error code, so two declared errors with the same `code` must have the same status and the same [`details_schema`](https://hinoki.caspel.dev/dev/errors.md#typed-error-details). Classes that agree (a subclass that only changes `commit`, a re-declaration) pass; a mismatch is one diagnostic naming both classes and the routes that declare them:

```python
from hinoki.rules import Actions, RuleSet

rules = RuleSet(Actions.require_consistent_errors())
```

## Security headers and request id

`Actions.require_security_headers(match="*", except_=())` (`HNK-SEC-001`, phase `startup`) runs when you add it to your `RuleSet`. Security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) and request id (`X-Request-Id`) are enabled by default in Hinoki, so an application using the defaults reports zero findings. The rule reports a violation only when a route, a `Mount`, or `SecuritySettings` actively disables them (`security_headers=False`, `request_id=False`, `Mount(..., excluded_security_headers=...)`, `SecuritySettings.excluded_headers`, `SecuritySettings.frame_options=None`, or `SecuritySettings.status_exclusions` with `status_excluded_headers`), with a fix hint naming the exact option to change. A `Mount(..., excluded_security_headers=())` that restores all headers overrides `SecuritySettings.excluded_headers` for its routes and passes. A project created by `hinoki new` turns the rule on for its package. Without it, `hinoki check` still [lists the route opt-outs](https://hinoki.caspel.dev/dev/inspect.md#check) and adds a note naming the rule and the handlers to put in `except_`; a probe that answers without the headers on purpose is accepted that way:

```python
from hinoki.rules import Actions

Actions.require_security_headers(match="shop.*", except_=["shop.api.health"])
```

```python
from hinoki import Hinoki, http
from hinoki.rules import Actions, RuleSet


@http.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


app = Hinoki(
    include=[health],
    rules=RuleSet(Actions.require_security_headers()),
)
```

## An opt-in rule: email templates

`EmailTemplatesMatch()` (`HNK-MAIL-001`, phase `static`) is listed in the table but runs only when you put it in your `RuleSet`. It reads every registered [email template](https://hinoki.caspel.dev/dev/email-templates.md) (the files included) and checks it against its context `Schema`, reporting one diagnostic per template that is refused. Because it reads files it declares the effect `files`, so `hinoki check` reports it as unverifiable unless you pass `--allow-effects`:

```python
from hinoki.rules import EmailTemplatesMatch, RuleSet

rules = RuleSet(EmailTemplatesMatch())
```

```sh
hinoki check --rules myproject.rules:rules --allow-effects
```

## An opt-in rule: the live schema

`rules.Models.match_live_schema(match="*")` (`HNK-DB-003`, phase `static`) compares the models whose module matches `match` with the database. It is the one rule that needs a connection, so it never runs at application startup, and `hinoki check` alone cannot decide it: with the rule in your `RuleSet` and no `--live`, it reports one `unverifiable` diagnostic (which fails like any other, and has no subject to waive) and opens no database. `hinoki check --live [--database URL]` reads the tables the project's models name, read-only, and reports one violation for each missing table or column and each type, nullability, key, foreign key or index that differs. `--live` enables the rule itself when your `RuleSet` does not list it. On SQLite a live `text` column matches a `datetime` field (a legacy table stores timestamps as text, and the model reads it as UTC, see [SQLite storage](https://hinoki.caspel.dev/dev/databases.md#sqlite-storage)); `varchar(n)` and every other type still differ, and so does `text` on other databases. A model column whose live type `check --live` cannot compare (such as `date`) is a violation that names the database type, not a missing column. A live column the models do not use is printed on standard error, never as a diagnostic: an adopted table legitimately has them. So is a live column whose name no model can declare (see the reserved names in [models](https://hinoki.caspel.dev/dev/models.md)); it is left to the database.

A missing model index or unique group is reported as declared on the model but missing in the database, with both remedies: plan and apply a migration that creates it, or remove the declaration. The message names only the declarations that can produce the finding: `@db.indexed` or `field(index=True)` for a one-column index, `@db.indexed` for a multi-column index, `@db.unique` for a unique group, `field(unique=True)` for a unique column. A live one-column unique index or the primary key satisfies a plain one-column index on the same column; it never satisfies a multi-column model index that contains the column, nor an index on another column. A multi-column index must match the model's columns in the same order (a live unique group on the same columns in the same order also counts), and a prefix of a longer live index does not count. Partial and expression indexes are not compared: when a table has one, its index messages end with a note saying so. On PostgreSQL an index with `INCLUDE` columns is read as one index over the key and the included columns together (`CREATE INDEX ON t (code) INCLUDE (title)` reads as `(code, title)`), so it does not satisfy `@db.indexed("code")`. The waiver subject is still `module.Class.columns`.

`hinoki migrations adopt` refuses while an index the models declare is missing, so adopt in four steps: remove the declaration, run `adopt`, restore the declaration, then run `hinoki migrations plan` (which writes the migration) and `hinoki migrations apply` (which creates the index). The adopt refusal message says the same. A limit: a model index that a live unique key or the primary key already satisfies is accepted by `adopt` and recorded in the baseline, although the database has no such separate index; removing the declaration later plans a `DROP INDEX` that fails on apply (see [migrations](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database)).

```python
from hinoki import rules

rules.RuleSet(rules.Models.match_live_schema(match="notes.*"))
```

```toml
# hinoki-rules.toml: the owner accepts one known drift for a while
[[waiver]]
rule = "HNK-DB-003"
target = "notes.apps.billing.models.Invoice.note"
reason = "the column ships with the next release"
owner = "data-team"
```

The subject of a violation is `module.Class.column` (`module.Class` when the table is missing), the same shape the other model rules use. PostgreSQL and SQLite are read; see [adopt an existing database](https://hinoki.caspel.dev/dev/migrations.md#adopt-an-existing-database).

## An opt-in rule: live defaults

`rules.Models.match_live_defaults(match="*")` (`HNK-DB-004`, phase `static`) answers a question the schema rule does not: who supplies each value the model writes. Hinoki sends every column on every insert, so a database default (`DEFAULT now()`, `DEFAULT gen_random_uuid()`, a sequence) is never used, and a column the database generates refuses the value. The rule is opt-in and `--live` never enables it: list it in your `RuleSet`. Auto-enabling it would turn every `id: UUID = pk()` over an existing `uuid PRIMARY KEY` into a failure. With the rule listed and no `--live` it reports one `unverifiable` diagnostic, like `HNK-DB-003`, and opens no database; with `--live` the one read of the live schema serves both rules.

It reads the declaration from the model's dataclass fields (`default` or `default_factory`), not from the migration state. One finding per column, at most:

| Live column | Model field | Finding |
| --- | --- | --- |
| generated: identity `ALWAYS`, `GENERATED ALWAYS AS (...)` stored or virtual | any | refuses the value Hinoki writes on every insert; the table cannot be written through the model |
| has a database default, or is identity `BY DEFAULT` | no `default` or `default_factory` | the database default is never used: declare `default_factory=...` or pass the column on every create |
| has a database default and is nullable | `default=None` | Hinoki writes `NULL` where the database default applied |
| `NOT NULL`, no database default, not generated | no default, and the column is a `uuid` or `bigint` primary key, `__updated_at__`, or a `@track_status` `changed_at` | every create must pass it: declare `pk(default_factory=...)` or `field(default_factory=utc_now)` |
| `bigint` primary key with a sequence (`nextval(...)`) or identity `BY DEFAULT` default | an application default | the database sequence is never advanced by Hinoki inserts; other writers to the table can collide |

An application default next to a database default on any other column is silent: the application wins on every insert, which is the declared intent. A text primary key is usually a natural key (a country code) and is not reported, and an ordinary required column is a normal caller-supplied field. On SQLite the single `INTEGER PRIMARY KEY` of an ordinary table is a row id alias that accepts the value Hinoki sends, so it is never a finding; in a `WITHOUT ROWID` table it is a plain column. A default of `NULL` (`DEFAULT NULL`, or PostgreSQL's `NULL::character varying`) is no default. The database default in a message is escaped when it holds control characters.

Support: the PostgreSQL read asks only for what the server supports (identity columns from PostgreSQL 10, generated columns from 12), so on an older server the rule sees no such columns and the read does not fail. PostgreSQL does not say whether a generated column is stored or virtual; Hinoki treats both alike. SQLite generated columns need `pragma_table_xinfo` (SQLite 3.26 or later); before that they are not read and the table carries a note.

```python
from hinoki import rules

rules.RuleSet(rules.Models.match_live_defaults(match="legacy.*"))
```

```sh
hinoki check --rules myproject.rules:rules --live --database postgresql://reader@db.internal/legacy
```

```text
orders.created_at has database default now(), which Hinoki never uses (it writes every column): declare default_factory=... on the field, or pass created_at on every create
```

A waiver names the rule and `module.Class.column`:

```toml
[[waiver]]
rule = "HNK-DB-004"
target = "legacy.models.Order.created_at"
reason = "the importer always passes it"
owner = "data-team"
```

## Choose what a rule covers

Action rules match `fnmatch` patterns against an action's qualified name:
`module.function` for a function, `module.Class.method` for an API class (named
after the class it is mounted on), and `module.<Model>Crud.<action>` for a
`crud(...)` value, where `module` is the one that calls `crud(...)`. A bare `health` matches nothing; write
`notes.api.health` or `*.health`. `except_` takes the same patterns and is how
you say "public on purpose". The Blog example names its exceptions once:

```python
# examples/blog/blog/rules.py
from hinoki import rules

PUBLIC = [
    "blog.apps.blog.api.health",
    "blog.apps.blog.api.Posts.listing",
    "blog.apps.blog.api.Posts.one",
    "blog.apps.blog.accounts.*.login",  # public on purpose: it is how you sign in
]
SIGNED_IN = ["blog.apps.blog.accounts.*.me"]  # any signed-in user, no permission

blog_rules = rules.RuleSet(
    rules.Actions.require_access(match="blog.*", except_=PUBLIC),
    rules.Actions.require_permissions(match="blog.*", except_=[*PUBLIC, *SIGNED_IN]),
    rules.Transactions.require_atomic(except_=["hinoki.ai.mcpapp.*"]),
    rules.Schemas.forbid_exposure("token_hash", "password_hash"),
    rules.Imports.forbid(source="blog.apps.blog.models", target="blog.apps.blog.api"),
    # ... and the other six rules, see the file
)
```

Blog passes `blog_rules` and its waiver file to `Hinoki(...)` by hand. Tracker
lists two sets in its manifest instead,
`rules = ["tracker.rules:policy", "tracker.rules:layers"]`, and its
`Hinoki(...)` call names no rules.

The model rules match the model's *module* (`blog.*`) and report unverifiable
when no model matches, even with `*`. In a project with `hinoki.toml`,
`hinoki check` and the application's start-up first import the models of every
`[[apps]]` entry (a module that cannot be imported stops the start, or is only
logged with `enforce_rules=False`), so they are found without importing them from the application
module. `require_access` and
`require_atomic`
report unverifiable when a pattern other than `*` matches no action. Neither
passes silently.

## Which rules run

The application's rules are, in this order of precedence:

1. `Hinoki(rules=...)`, when you pass it. An explicit argument wins, even an
   empty `RuleSet()`, and the manifest is not read for rules.
2. The `[project] rules` list of `hinoki.toml`, when `rules=` is omitted and the
   manifest's `project.application` names the module that builds the app.
3. Otherwise none.

`rules` is a list of `module:attribute` entries, each a `RuleSet`. The sets are
merged in the order listed into one `RuleSet`, so the report keeps that order.
The same rule (same id and summary) listed by two entries is a `ProjectError`
naming both entries, never a silent override; rules that share an id but differ
in their arguments, such as two `rules.Imports.forbid(...)`, are different rules. An entry that does not import, is not a `RuleSet`, or
a list of anything else is rejected the same way. You edit the list by hand;
no command writes it. `manifest_rules()` (from `hinoki.project`) is the explicit
form, for `Hinoki(rules=manifest_rules())` or a test.

`hinoki check` and `hinoki mcp` run `--rules MODULE:ATTRIBUTE` when you give it
and otherwise the app's own rules, which are the two sources above.

## When rules run

| Where | Rules | Waivers | On failure |
| --- | --- | --- | --- |
| Application startup (`hinoki dev`, `hinoki serve`, any ASGI server, the test clients) | startup rules of the [application's rules](https://hinoki.caspel.dev/dev/rules.md#which-rules-run) | the [waiver file](https://hinoki.caspel.dev/dev/rules.md#which-waiver-file) | startup fails with `RegistrationError` listing every failing diagnostic |
| `hinoki check` | both phases (or `--phase`) | the waiver file, or `--waivers` | exit code `1` |
| `hinoki mcp` | both phases | the waiver file, or `--waivers` | reported to the agent |

Startup enforcement means a broken promise never serves traffic. During a
migration you can pass `enforce_rules=False` to `Hinoki(...)`: violations are
then logged as a warning instead.

## Read the results

`hinoki check` prints one line per finding, with its location and a `fix:` hint.
This output comes from a deliberately broken project in Hinoki's own tests,
checked from a clone of the repository:

```sh
hinoki check tests.projects.rulesapp:create_app --rules tests.projects.rulesapp:rules
```

```text
tests/projects/rulesapp.py:7: HNK-ACC-001 [violated] GET /health (health) declares no access policy
  fix: add access=<policy> to the action, or access=Public("reason") when it is public on purpose (except_ also exempts it)
tests/projects/rulesapp.py:12: HNK-ACC-001 [violated] POST /items (create) declares no access policy
  fix: add access=<policy> to the action, or access=Public("reason") when it is public on purpose (except_ also exempts it)
tests/projects/rulesapp.py:12: HNK-TXN-001 [violated] POST /items (create) does not declare atomic=True
  fix: add atomic=True to the action (or declare it on a RouteGroup(..., atomic=True) group)
2 rule(s): 3 violated, 0 unverifiable, 0 waived
```

Each status means one thing: **violated** (demonstrated), **unverifiable** (the
check could not decide: a dynamic import, a pattern that matched nothing, a
return type that does not name its schema, or a rule that crashed), **waived**
and **warning** (a notice about the waiver file itself). Unverifiable fails like
a violation; it is never a pass. A warning never fails.

The fix line each rule prints:

| ID | `fix:` |
| --- | --- |
| `HNK-ACC-001` | add access=<policy> to the action, its RouteGroup or its API class, or access=Public("reason") on the action when it is public on purpose (except_ also exempts it) |
| `HNK-ACC-002` | name at least one permission in the Access policy of the action |
| `HNK-API-001` | return a Schema (for example PostOut.from_model(row)) instead of the Model |
| `HNK-API-002` | annotate the action's return type (a Schema, or None for status 204) |
| `HNK-API-003` | return Page[Item] or CursorPage[Item] and paginate the action |
| `HNK-API-004` | give the error classes that share a code the same status and the same details_schema, or give each its own code |
| `HNK-SEC-001` | names the exact option to restore: remove `security_headers=False` / `request_id=False` from the action, clear `Mount(..., excluded_security_headers=...)`, or remove exclusions from `SecuritySettings` (`excluded_headers`, `frame_options=None`, `status_exclusions`) |
| `HNK-TXN-001` | add atomic=True to the action, or declare it on its RouteGroup(..., atomic=True) or API class; an action that must not hold a transaction says why with atomic=db.NoTransaction("reason") (except_ also exempts it) |
| `HNK-SCH-001` | remove the field from the response Schema, or return a Schema that does not carry it |
| `HNK-SCH-002` | bound the field: Annotated[str, Field(max_length=...)] or one_of=... |
| `HNK-DB-001` | name the table with @db.table(...) or table=... on the model |
| `HNK-DB-002` | index the column: @db.indexed("<column>") on the model, or an index or unique group that starts with it |
| `HNK-DB-003` | change the model or migrate the database so both agree |
| `HNK-DB-004` | declare the value on the model (default_factory=...), or pass it on every create |
| `HNK-MAIL-001` | change the template or its context Schema so every variable exists and every field is used |
| `HNK-IMP-001` | move the code to an allowed layer, or depend on it through the layer in between |

`hinoki check --format json` prints the same diagnostics as versioned data
(`schema_version`, `rules`, `summary`, and per diagnostic `rule`, `severity`,
`phase`, `status`, `message`, `location`, `explanation`, `subject`, `waiver`,
`fix`) for CI, editors and agents. `summary` counts each status (`violated`,
`unverifiable`, `waived`, `warning`) and adds `failing`, the number that sets
the exit code. `schema_version` is `2`: version 1 reported waiver notices as
`violated` and had no `warning` count. Exit codes: `0` clean, `1` failing, `2`
the check could not run. The other options are on
[Inspect an application](https://hinoki.caspel.dev/dev/inspect.md#check).

## Accept an exception with a waiver

Prefer `except_` for things that are public or special *by design*. A waiver is
for a known violation the owner accepts for a while. It lives in
`hinoki-rules.toml` at the project root, which `hinoki new` creates:

```toml
# hinoki-rules.toml
[[waiver]]
rule = "HNK-ACC-001"
target = "tests.projects.rulesapp.health"
reason = "liveness probe is public by design"
owner = "platform-team"
expires = 2027-01-31
```

`rule`, `target`, `reason` and `owner` are required. `target` is an `fnmatch`
pattern on the diagnostic's subject and must be bounded: a literal prefix of at
least five characters containing a dot (`shop.api.*`, never `*`). `expires` is
optional and must be a TOML date, written without quotes; the waiver applies
through that day and expires once the current UTC date is later. The waived diagnostic
keeps its line and gains the decision:

```text
tests/projects/rulesapp.py:7: HNK-ACC-001 [waived] GET /health (health) declares no access policy
  fix: add access=<policy> to the action, or access=Public("reason") when it is public on purpose (except_ also exempts it)
    waived: liveness probe is public by design (platform-team, until 2027-01-31)
```

An expired waiver stops applying and reports `HNK-WVR-002`; one that matches
nothing reports `HNK-WVR-001`. Both have status `warning`: they print as
`[warning]`, count under `warning(s)` in the summary (`summary.warning` in JSON)
and never change the exit code. A diagnostic that means "the rule
could not do its job" cannot be waived. An invalid or unreadable file makes
`hinoki check` exit with `2`.

### Which waiver file

`hinoki check`, `hinoki mcp` and application startup read the same file:

1. The file named by `Hinoki(waivers=...)`, or by `--waivers` on `check` and
   `mcp`. A named file must exist.
2. Otherwise `hinoki-rules.toml` at the project root: the directory of the
   nearest `hinoki.toml`, searched from the working directory upwards. Running
   from a subdirectory of the project finds the same file.
3. Without a `hinoki.toml`, `hinoki-rules.toml` in the working directory.

<!-- doctest: skip reason="fragment: Hinoki is defined outside this block" -->
```python
app = Hinoki(rules=rules, waivers="config/hinoki-rules.toml")
```

A missing default file means no waivers. A directory or a broken symbolic link
with that name is an error, not an absent file. `hinoki mcp --waivers PATH` also
applies `PATH` to the app that `run_scenario` starts.

### Waivers at startup

Application startup applies the waiver file the same way as `hinoki check`.
This app requires access on every
action, yet it starts and serves `/health` because the owner waived it. It
passes `rules=` by hand, the explicit form, to keep the example in one file:

```python
# shop/main.py
from hinoki import Hinoki, Schema, http, rules


class Health(Schema):
    status: str


@http.get("/health")
def health() -> Health:
    return Health(status="ok")


app = Hinoki(rules=rules.RuleSet(rules.Actions.require_access()), include=[health])
```

```toml
# hinoki-rules.toml
[[waiver]]
rule = "HNK-ACC-001"
target = "shop.main.health"
reason = "liveness probe is public by design"
owner = "platform-team"
```

Without the waiver, `hinoki serve` fails at startup with
`RegistrationError: 1 rule violation(s)`.

At startup:

- An absent default file means no waivers.
- An invalid or unreadable file, or a missing file named with `waivers=`, fails
  startup with `RegistrationError` ("invalid waivers:
  .../hinoki-rules.toml: waiver #1: missing target"), even with
  `enforce_rules=False`.
- An expired waiver does not apply: the violation fails startup and the
  `RegistrationError` also lists the `HNK-WVR-002` notice. Without a remaining
  violation the notice is logged as a warning.
- `HNK-WVR-001` (unused waiver) is reported only by `hinoki check` and
  `hinoki mcp`: startup runs only the startup rules, so a waiver for a static
  rule such as `HNK-IMP-001` is expected to match nothing there.

Waivers are the owner's decision: tools read the file and never write it. Put it
under CODEOWNERS; the generated `AGENTS.md` tells agents the same.

## Your own rules

Subclass `hinoki.rules.Rule` with a stable `id`, an `explanation`, an optional
`fix` and a `check` that yields diagnostics. `phase` defaults to
`Phase.STARTUP` and `severity` to `Severity.ERROR`.

```python
# notes/rules.py
from collections.abc import Iterator

from hinoki.rules import Diagnostic, Project, Rule, qualified, where


class NoDelete(Rule):
    id = "NOTES-API-001"
    explanation = "This project archives rows instead of deleting them."
    fix = "use PATCH to set archived=true"

    def check(self, project: Project) -> Iterator[Diagnostic]:
        for route in project.app.routes:
            if route.method == "DELETE":
                yield self.diagnostic(
                    f"DELETE {route.path} removes a row",
                    where(route.handler),
                    subject=qualified(route),
                )
```

Add `NoDelete()` to the `RuleSet`. `where(obj)` gives a `file:line` location;
`qualified(route)` gives the subject that waivers match (without a subject the
location is used; an empty subject cannot be waived). A rule that needs side
effects (running code, files, network, a database) lists them in `effects` and
only runs under `hinoki check --allow-effects`; at startup it is refused and
reported as unverifiable. `RuleSet` raises `ValueError` for an empty ID or the
same ID twice.

## Errors and edge cases

- A rule that raises is reported as `unverifiable` with "the rule failed to run", never skipped.
- `HNK-IMP-001` runs only in `hinoki check` and `hinoki mcp`; it needs the source files of the checked packages (`--package`, default: the target's top-level package).
- The model rules in a project without models are unverifiable, which is why the scaffold keeps them commented out.

## See also

- [Inspect an application](https://hinoki.caspel.dev/dev/inspect.md#check): every `hinoki check` option.
- [Authentication and access](https://hinoki.caspel.dev/dev/authentication.md): what `HNK-ACC-001/002` ask for.
- [Build with a coding agent](https://hinoki.caspel.dev/dev/ai-workflow.md): the same diagnostics for agents through `hinoki mcp`.
