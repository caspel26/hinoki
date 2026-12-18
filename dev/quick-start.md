# Quick start

Create a project, run its tests, add a model with generated routes and serve it. Everything runs locally; the
database is a SQLite file.

## Create a project

[Install Hinoki](https://hinoki.caspel.dev/dev/getting-started.md), then run, from the directory where the
project should go:

```sh
hinoki new
```

`hinoki new` asks only what it needs. Give these answers and keep the other
defaults:

| Prompt | Default | Answer |
| --- | --- | --- |
| Project name | | `notes` |
| Parent directory | `.` | `.` |
| Database | `none` | `sqlite` |
| Server | `kiso` | `kiso` |
| Agent instructions (AGENTS.md, CLAUDE.md)? | yes | yes |
| Development MCP config (.mcp.json)? | yes | yes |
| Agent skills? | no | no |
| Initialize a git repository? | yes | yes |
| Install dependencies (uv sync)? | yes | yes |
| Create an app now? | yes | yes |
| App name | `core` | `entries` |

It writes the project and the `entries` app, runs `git init` and `uv sync`, and
prints the next commands. The files that matter:

```text
notes/
├── hinoki.toml        manifest: application, routes and the entries app
├── notes/
│   ├── main.py        the application
│   ├── api.py         GET /health
│   ├── routes.py      routes = [health]
│   ├── settings.py    typed settings, NOTES_* variables
│   ├── rules.py       architecture rules
│   └── apps/
│       └── entries/   starter app registered in hinoki.toml
│           ├── api.py
│           ├── routes.py
│           ├── models.py
│           └── migrations/
├── tests/             pytest suite
└── AGENTS.md          agent instructions
```

The generated project serves `/health`. The `entries` app starts with an empty
route list and space for its models and migrations;
[Add a model and generated routes](https://hinoki.caspel.dev/dev/quick-start.md#add-a-model-and-generated-routes) fills them
in. Choosing no at **Create an
app now?** creates just the project. [Add another app](https://hinoki.caspel.dev/dev/quick-start.md#add-another-app) shows
how to add one later.

!!! tip "Scripts and CI"
    `hinoki new notes --no-input --database sqlite --git --install --app entries`
    gives the same answers without prompts. Plain `--no-input` uses the defaults
    instead: no database, no `git init`, no `uv sync` and no app. All options are
    in [`hinoki new`](https://hinoki.caspel.dev/dev/new-project.md).

## Check and test it

```sh
cd notes
uv run hinoki check
uv run pytest
```

`hinoki check` runs the project's rules (the nine listed in `notes/rules.py`)
and prints one line for each; a violation names the file, the line and a fix.
The test calls `/health` in process and needs no database. Run both again after
every change, as `AGENTS.md` tells an agent to.

## Serve it

```sh
uv run hinoki dev
```

`hinoki dev` serves on `http://127.0.0.1:8000` and reloads when a file changes. In another terminal:

```sh
curl http://127.0.0.1:8000/health
```

```text
{"status":"ok"}
```

At startup `hinoki dev` logs a warning that `allowed_hosts is '*'`: the
application answers to any `Host` header. It is harmless on your machine. To
name the hosts you serve, and silence it, add
`NOTES_ALLOWED_HOSTS=127.0.0.1,localhost` to `.env`; see
[`allowed_hosts`](https://hinoki.caspel.dev/dev/web-security.md#allowed_hosts).

Open `http://127.0.0.1:8000/docs` for the generated OpenAPI UI, or run
`uv run hinoki routes` to inspect the route map that `Hinoki(settings=ProjectSettings, ...)`
loaded automatically from `notes/routes.py` (`[project] routes` in `hinoki.toml`):

```sh
uv run hinoki routes
```

```text
GET     /health  public                   notes.api.health
```

## What the manifest does

`hinoki.toml` registers the application, the project's route map (`[project] routes`),
the rules it runs and each app's persistence and dependencies. `notes/main.py`
loads `[project] routes` automatically, while `notes/routes.py` decides which
apps are mounted over HTTP:

```toml
[project]
application = "notes.main:app"
routes = "notes.routes:routes"
rules = ["notes.rules:project_rules"]
```

`notes/main.py` declares the application:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/main.py
from hinoki import Hinoki

from notes.settings import ProjectSettings

app = Hinoki(
    settings=ProjectSettings,  # NOTES_* variables and .env
    title="Notes",
    openapi_url="/openapi.json",
    docs_url="/docs",
)  # routes, rules and middleware come from hinoki.toml
```

`Hinoki(settings=ProjectSettings, ...)` reads `hinoki.toml` automatically,
loading `notes/routes.py` (`[project] routes`) and `rules`, so `main.py` stays
short. Commands read the same manifest, so inside the project they need no
module paths.

## Where the database is configured

Answering `sqlite` added one field to `notes/settings.py`:

```python
# notes/settings.py
from hinoki import settings


class ProjectSettings(settings.AppSettings, prefix="NOTES_", dotenv=".env"):
    database: settings.DatabaseSettings
```

With no value set, it is the SQLite file `.hinoki/local.sqlite3`. Each field
of `DatabaseSettings` is a `NOTES_DATABASE__<FIELD>` variable (two underscores
between the group and the field), read from the environment or from `.env` in
the project directory. `uv run hinoki settings` lists every variable and where
its value came from. To use another file:

```sh
# .env
NOTES_DATABASE__URL=sqlite://./.hinoki/notes.sqlite3
```

[Configure a database](https://hinoki.caspel.dev/dev/databases.md) covers PostgreSQL, MySQL and MariaDB, and
connection fields instead of a URL. The project has no models yet; add them in
the app, as [the next section](https://hinoki.caspel.dev/dev/quick-start.md#add-a-model-and-generated-routes) and the
[tutorial](https://hinoki.caspel.dev/dev/tutorial/index.md) show.

## Add a model and generated routes

The project serves only `/health` so far. Give `entries` a table and the routes
for it. Replace `notes/apps/entries/models.py`:

```python
# notes/apps/entries/models.py
from uuid import UUID, uuid4

from hinoki import db
from hinoki.orm import Model, field, pk


@db.ordered_by("title")
@db.table("entries")
class Entry(Model):
    id: UUID = pk(default_factory=uuid4)
    title: str = field(max_length=80, index=True)
    body: str = ""
```

Create `notes/apps/entries/schemas.py` with what a client sends and receives:

```python
# notes/apps/entries/schemas.py
from typing import Annotated
from uuid import UUID

from hinoki import Field, Schema


class EntryIn(Schema):
    title: Annotated[str, Field(min_length=1, max_length=80, strip=True)]
    body: Annotated[str, Field(max_length=10_000)] = ""


class EntryOut(Schema):
    id: UUID
    title: str
    body: str
```

Replace `notes/apps/entries/routes.py`. One `crud(...)` value generates the
list, retrieve and create routes:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/apps/entries/routes.py
from hinoki import Includable, Public, crud

from .models import Entry
from .schemas import EntryIn, EntryOut

routes: list[Includable] = [
    crud(
        Entry,
        path="/entries",
        read=EntryOut,
        create=EntryIn,
        access=Public("the quick start has no sign-in"),
    )
]
```

`hinoki check` refuses an action with no access policy, so the quick start
names the public choice and its reason. A real application passes an `Access`
policy; see [CRUD generation](https://hinoki.caspel.dev/dev/crud.md). Add the routes to the project's route
map. `crud(...)` already carries its `/entries` path, so spread the list
instead of mounting it under a prefix:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/routes.py
from hinoki import Includable

from notes.api import health
from notes.apps.entries.routes import routes as entries_routes

routes: list[Includable] = [health, *entries_routes]
```

Plan the migration and apply it. `plan` writes
`notes/apps/entries/migrations/0001-create-table-entries.sql`, which you should
read; `apply` creates `.hinoki/local.sqlite3`. The application never migrates at
startup.

```sh
uv run hinoki migrations plan
uv run hinoki migrations apply
```

```text
create table entries
wrote notes/apps/entries/migrations/0001-create-table-entries.sql
entries: 0001-create-table-entries
```

Each command also prints a `database:` line naming the SQLite file. List the
routes, then serve:

```sh
uv run hinoki routes
uv run hinoki dev
```

```text
GET     /entries            public                   notes.apps.entries.routes.EntryCrud.list
POST    /entries            public                   notes.apps.entries.routes.EntryCrud.create
GET     /entries/{item_id}  public                   notes.apps.entries.routes.EntryCrud.retrieve
GET     /health             public                   notes.api.health
```

In another terminal, create an entry and list the entries:

```sh
curl -X POST http://127.0.0.1:8000/entries -H 'content-type: application/json' -d '{"title":"First entry","body":"Hello"}'
curl http://127.0.0.1:8000/entries
```

```text
{"id":"a3d27e8f-7728-4460-9cb8-82899cf3053a","title":"First entry","body":"Hello"}
{"items":[{"id":"a3d27e8f-7728-4460-9cb8-82899cf3053a","title":"First entry","body":"Hello"}],"page":1,"page_size":20,"total":1,"pages":1}
```

The `id` differs on every run. Add `update=` and `delete=True` to `crud(...)` for
the other two routes; [CRUD generation](https://hinoki.caspel.dev/dev/crud.md) lists every option.

## Your first app

Models live in apps, not in the project package. `hinoki new` created `entries`
when you answered the last question:

```text
notes/apps/entries/
├── api.py         starter for the app’s endpoints
├── routes.py      the app’s route list
├── models.py      starter for the app’s models
└── migrations/    migration package
```

It is registered in `hinoki.toml`:

```toml
[[apps]]
name = "entries"
models = "notes.apps.entries.models"
migrations = "notes.apps.entries.migrations"
requires = []
```

There are two ways to wire an app's route list into `notes/routes.py`:

- Spread a list whose entries already carry absolute paths, as `*entries_routes`
  does above for `crud(..., path="/entries")`.
- Mount a list whose endpoints declare relative paths under a URL prefix with
  `Mount` — for example, for a second app such as `billing` created below:

<!-- doctest: skip reason="imports notes, a module of the reader's own project or an optional dependency" -->
```python
# notes/routes.py
from hinoki import Includable, Mount

from notes.api import health
from notes.apps.billing.routes import routes as billing_routes
from notes.apps.entries.routes import routes as entries_routes

routes: list[Includable] = [health, *entries_routes, Mount("/billing", billing_routes)]
```

Endpoints inside `billing` then declare paths relative to the `/billing` prefix.

App names are lower-case letters and digits with single underscores between words
(for example `api_v1`), starting with a letter. Define the
app's models in `notes/apps/entries/models.py`, then
`uv run hinoki migrations plan entries`; [9. Projects and apps](https://hinoki.caspel.dev/dev/tutorial/9-projects.md)
walks through it.

### Add another app

If you answered no, or want a second app, create it from the project:

```sh
uv run hinoki app create billing
```

## Next

- [Tutorial](https://hinoki.caspel.dev/dev/tutorial/index.md): build an API layer by layer.
- [9. Projects and apps](https://hinoki.caspel.dev/dev/tutorial/9-projects.md): add an app with its own
  models and migrations to this project.
- [Notes example](https://github.com/caspel26/hinoki/tree/main/examples/notes):
  a separate, complete project with a model, schemas and generated CRUD routes.
