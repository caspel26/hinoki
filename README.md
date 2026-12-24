<p align="center">
  <a href="https://hinoki.caspel.dev/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="assets/readme/lockup-dark.svg">
      <img src="assets/readme/lockup-light.svg" alt="Hinoki" width="360">
    </picture>
  </a>
</p>

<p align="center">
  <strong>Typed Python APIs. Architecture rules you can run.</strong><br>
  <sub>High-throughput Python API framework powered by a Rust HTTP server and SQL ORM. One typed declaration drives routing, validation, OpenAPI, architecture rules, and MCP.</sub>
</p>

<p align="center">
  <a href="https://github.com/caspel26/hinoki/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/caspel26/hinoki/ci.yml?branch=main&label=CI&labelColor=1d1a24"></a>
  <a href="https://codecov.io/gh/caspel26/hinoki"><img alt="Coverage" src="https://codecov.io/gh/caspel26/hinoki/branch/main/graph/badge.svg?labelColor=1d1a24"></a>
  <a href="https://sonarcloud.io/project/overview?id=caspel26_hinoki"><img alt="Quality gate" src="https://sonarcloud.io/api/project_badges/measure?project=caspel26_hinoki&metric=alert_status"></a>
  <a href="https://github.com/caspel26/hinoki/actions/workflows/codeql.yml"><img alt="CodeQL" src="https://img.shields.io/github/actions/workflow/status/caspel26/hinoki/codeql.yml?branch=main&label=CodeQL&labelColor=1d1a24"></a>
  <a href="https://pypi.org/project/hinoki-api/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/hinoki-api?color=g&logo=pypi&logoColor=white&labelColor=1d1a24"></a>
  <a href="https://github.com/astral-sh/ruff"><img alt="Ruff" src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json"></a>
  <a href="https://github.com/astral-sh/uv"><img alt="uv" src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json"></a>
  <a href="https://mypy-lang.org/"><img alt="Checked with mypy" src="https://www.mypy-lang.org/static/mypy_badge.svg"></a>
  <img alt="Python 3.12, 3.13 and 3.14" src="https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-7a55c4?labelColor=1d1a24">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-7a55c4?labelColor=1d1a24"></a>
</p>

<p align="center">
  <a href="https://hinoki.caspel.dev/dev/">Documentation</a> ·
  <a href="https://hinoki.caspel.dev/dev/quick-start/">Quick start</a> ·
  <a href="https://hinoki.caspel.dev/dev/tutorial/">Tutorial</a> ·
  <a href="https://hinoki.caspel.dev/dev/benchmarks/">Benchmarks</a> ·
  <a href="examples/README.md">Examples</a> ·
  <a href="https://pypi.org/project/hinoki-api/">PyPI</a> ·
  <a href="https://hinoki.caspel.dev/dev/status/">Status</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="assets/readme/demo.png">
    <img src="assets/readme/demo.apng" alt="In an editor window with a terminal panel, hinoki new creates the blog project and the posts app. The editor opens api.py; hinoki check flags line 13, a POST route missing atomic=True (HNK-TXN-001), with its fix. The line is marked, atomic=True is typed into the decorator and saved, and hinoki check passes with 0 violated rules. hinoki dev starts Kiso with its docs URL, and curl POST /posts/drafts returns 201 Created with the new draft." width="840">
  </picture>
</p>
<p align="center"><sub>Real CLI output recorded by <a href="scripts/readme_demo.py"><code>scripts/readme_demo.py</code></a> in a drawn editor window; waits are shortened, the fix typed in the editor is saved to disk before the second check, and the posts app's other files and migrations are written off screen.</sub></p>

> [!NOTE]
> The package is named `hinoki-api`; the [`hinoki` package on PyPI](https://pypi.org/project/hinoki/) is an unrelated project. Review migrations and test against disposable data before you apply them. The [status page](https://hinoki.caspel.dev/dev/status/) states the compatibility policy for the `0.1.x` line and lists what is not available yet.

Apps run on **Kiso**, Hinoki's own HTTP server, written in Rust on hyper, tokio and rustls; `--server granian` runs [Granian](https://github.com/emmett-framework/granian) instead. You declare schemas, access policies and `atomic` writes in plain Python, and `hinoki check` turns architecture rules into findings with a file, a line and a fix. Projects are agent-ready out of the box, with built-in application and development MCP servers and a generated `AGENTS.md`.

<p align="center">
  <a href="#enforce-architecture-with-hinoki-check">hinoki check</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#write-an-api">Write an API</a> ·
  <a href="#what-you-get">What you get</a> ·
  <a href="#examples">Examples</a> ·
  <a href="#interactive-api-docs">API docs</a> ·
  <a href="#admin">Admin</a> ·
  <a href="#python-and-rust">Python and Rust</a> ·
  <a href="#status">Status</a>
</p>

## Enforce architecture with `hinoki check`

A project declares its architecture contracts in plain Python (`rules.py`), and `hinoki check` verifies every endpoint against them before the server starts ([rules guide](docs/rules.md)):

```python
# blog/rules.py (excerpt of the nine rules generated by hinoki new)
from hinoki import rules

project_rules = rules.RuleSet(
    rules.Actions.require_access(match="blog.*", except_=["blog.api.health"]),
    rules.Actions.require_permissions(match="blog.*", except_=["blog.api.health"]),
    rules.Transactions.require_atomic(),
    # ... plus the other six rules generated by hinoki new
)
```

These **project rules** set the invariants for the whole codebase; on individual endpoints, the author satisfies them with explicit options such as `access=writers` and `atomic=True` on `@http.*`, `RouteGroup`, or `crud(...)`. If a write route omits `atomic=True` (`writers` is the `Access` policy from [Write an API](#write-an-api)):

```python
# blog/apps/posts/api.py
@http.post("/drafts", access=writers, status=201)
async def create_draft(data: PostIn) -> PostOut:
    return PostOut.from_model(await Post.acreate(data))
```

`hinoki check` fails with the rule ID, file, line, and fix:

```console
$ hinoki check
blog/apps/posts/api.py:13: HNK-TXN-001 [violated] POST /posts/drafts (create_draft) does not declare atomic=True
  fix: add atomic=True to the action, or declare it on its RouteGroup(..., atomic=True) or API class; an action that must not hold a transaction says why with atomic=db.NoTransaction("reason") (except_ also exempts it)
9 rule(s): 1 violated, 0 unverifiable, 0 waived
```

Adding `atomic=True` to `@http.post("/drafts", access=writers, atomic=True, status=201)` clears the finding:

```console
$ hinoki check
9 rule(s): 0 violated, 0 unverifiable, 0 waived
```

## How it works

You declare once. Routing, validation, the OpenAPI document, rules and the development tools read the same declaration; table changes follow a separate, explicit lane.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/readme/arch-dark.svg">
    <img src="assets/readme/arch-light.svg" alt="Architecture: Model, Schema and Endpoint declarations form one declared contract, which routing, validation, access and transactions, the OpenAPI document, hinoki check rules and the development MCP all read. Table changes follow a separate lane: migrations plan, a reviewed SQL file, an explicit apply, then the database." width="860">
  </picture>
</p>

Every request goes through the same steps, in this order. Validation, access and the transaction fail in different ways, so the order is part of the contract ([request lifecycle](docs/request-lifecycle.md)).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/readme/flow-dark.svg">
    <img src="assets/readme/flow-light.svg" alt="Request flow: the server accepts the request, Hinoki routes it, checks access, binds and validates the input, opens a transaction, calls the handler, renders the response and commits. On an error an open transaction rolls back first, and the error response carries a request ID." width="860">
  </picture>
</p>

The router, request parsing and schema validation run in the Rust extension; your handler is plain Python. On an error, an open transaction rolls back before the error response is produced, and every response carries a request ID.

## Quick start

Install Hinoki from PyPI as `hinoki-api` with [uv](https://docs.astral.sh/uv/); wheels cover Linux and macOS only (on Windows, use WSL), and CI tests Linux with Python 3.12–3.14. The [installation guide](docs/getting-started.md) also covers building from source.

```sh
uv tool install hinoki-api
hinoki new blog   # asks for database, server, agent files, MCP, skills, git, install and a first app
cd blog
uv run hinoki dev # API docs at http://127.0.0.1:8000/docs
```

From a second terminal, once `hinoki dev` reports that it is listening, `curl http://127.0.0.1:8000/health` returns `{"status":"ok"}`. The [Quick start](docs/quick-start.md) walks through the prompts.

## Write an API

`hinoki new` writes the application as a module-level `app` in `blog/main.py`. `hinoki.toml` names it, with the project's route map, its rules and its apps, so commands inside the project take no target:

```toml
[project]
application = "blog.main:app"
routes = "blog.routes:routes"
rules = ["blog.rules:project_rules"]

[[apps]]
name = "posts"
models = "blog.apps.posts.models"
migrations = "blog.apps.posts.migrations"
requires = []
```

```sh
uv run hinoki dev      # serve on Kiso, reload on changes
uv run hinoki check    # run the project's rules
uv run hinoki routes   # list every route with its access policy
```

An app holds models, `Schema` classes at the API boundary, access policies and routes. Answer yes to "Create an app now?" in `hinoki new` (or pass `--app posts`), or run `hinoki app create posts` later; either registers the app in `hinoki.toml` as above.

```python
# blog/apps/posts/models.py
from uuid import UUID, uuid4

from hinoki import db
from hinoki.orm import Model, field, pk


@db.table("posts")
class Post(Model):
    id: UUID = pk(default_factory=uuid4)
    title: str = field(max_length=80, index=True)
    body: str = field(max_length=2000, default="")
```

```python
# blog/apps/posts/schemas.py
from typing import Annotated
from uuid import UUID

from hinoki import Field, Schema
from hinoki.filters import Eq, FilterSet, Search
from hinoki.schema import derive

from blog.apps.posts.models import Post


class PostIn(Schema):
    title: Annotated[str, Field(min_length=1, max_length=80)]
    body: Annotated[str, Field(max_length=2000)] = ""


@derive(Post, only=("title", "body"), partial=True)
class PostPatch(Schema): ...


class PostOut(Schema):
    id: UUID
    title: str
    body: str


class PostStats(Schema):
    total: int


class PostFilters(FilterSet):
    title: Eq[str]
    search = Search("title", "body")
    ordering = ("title",)
```

An `Access` policy pairs a token check with the permissions it requires ([authentication](docs/authentication.md)). Here readers and writers need different permissions:

```python
# blog/apps/posts/access.py
from hinoki import Access, Caller
from hinoki.auth import BearerAuth, Permission


class PostPermission(Permission):
    READ = "posts:read"
    WRITE = "posts:write"


class Tokens(BearerAuth[str]):
    async def resolve_token(self, token: str) -> Caller[str] | None:
        if token != "demo-token":  # replace with a lookup of a hashed token
            return None
        return Caller(id="ann", user="ann", permissions=set(PostPermission))


readers = Access(auth=Tokens(), permissions=[PostPermission.READ])
writers = Access(auth=Tokens(), permissions=[PostPermission.WRITE])
```

`crud` generates the list, retrieve, create, update and delete actions, applies a policy to each and wraps writes in a transaction. Anything else is a plain function with an `@http` decorator (`@http.get`, `@http.post`, `@http.put`, `@http.patch`, `@http.delete`) that takes the same `access` and `atomic` options:

```python
# blog/apps/posts/api.py
from hinoki import http

from blog.apps.posts.access import readers
from blog.apps.posts.models import Post
from blog.apps.posts.schemas import PostStats


@http.get("/stats", access=readers)
async def stats() -> PostStats:
    return PostStats(total=await Post.all().acount())
```

```python
# blog/apps/posts/routes.py
from hinoki import Includable, crud
from hinoki.resources import CrudAccess

from blog.apps.posts.access import readers, writers
from blog.apps.posts.api import stats
from blog.apps.posts.models import Post
from blog.apps.posts.schemas import PostFilters, PostIn, PostOut, PostPatch

routes: list[Includable] = [
    crud(
        Post,
        path="",
        read=PostOut,
        create=PostIn,
        update=PostPatch,
        delete=True,
        access=CrudAccess(default=writers, list=readers, retrieve=readers),
        filters=PostFilters,
    ),
    stats,
]
```

The project's route map decides which apps are exposed over HTTP; `main.py` does not change:

```python
# blog/routes.py
from hinoki import Includable, Mount

from blog.api import health
from blog.apps.posts.routes import routes as posts_routes

routes: list[Includable] = [health, Mount("/posts", posts_routes)]
```

```console
$ hinoki routes
GET     /health           public                   blog.api.health
GET     /posts            Tokens[posts:read]       blog.apps.posts.routes.PostCrud.list
POST    /posts            Tokens[posts:write]      blog.apps.posts.routes.PostCrud.create
GET     /posts/stats      Tokens[posts:read]       blog.apps.posts.api.stats
DELETE  /posts/{item_id}  Tokens[posts:write]      blog.apps.posts.routes.PostCrud.delete
GET     /posts/{item_id}  Tokens[posts:read]       blog.apps.posts.routes.PostCrud.retrieve
PATCH   /posts/{item_id}  Tokens[posts:write]      blog.apps.posts.routes.PostCrud.update
```

The list accepts `?title=...`, `?search=...` and `?ordering=title` from the `FilterSet`, and pages by number. Input is validated before the handler runs and a response contains only its declared fields. Tables change only through reviewed SQL: `hinoki migrations plan posts` writes the migration, `hinoki migrations apply` runs it. For several handwritten actions, group the `@http` functions on a `RouteGroup`, which shares a path, an access policy and a transaction across its actions, or use a class-based `API` with `crud` hooks ([function-based APIs](docs/function-endpoints.md), [CRUD](docs/crud.md), [class-based APIs](docs/class-endpoints.md), [middleware](docs/middleware.md)).

## What you get

| Area | What it gives you |
| --- | --- |
| **Contracts** | `Schema` input and output, access policies, `atomic` writes and declared errors drive validation, the OpenAPI document and the test client. Generated lists take client filters, ordering and search from a `FilterSet`. |
| **Rules** | `hinoki check` has sixteen built-in rules: access, permissions, return types, pagination, transactions, model responses, exposed fields, string limits, pinned tables, foreign-key indexes, import direction and, when you list them, security headers, consistent error codes, email templates that match their context and models that match the live database or rely on defaults Hinoki never uses (`check --live`). A new project turns on nine. Each finding names a file, a line and a fix; a waiver needs an owner and a reason. |
| **Data** | SQLite, PostgreSQL, MySQL and MariaDB, explicit relation loading, and SQL migration files you review. Importing an app never connects to a database. |
| **Tools** | Typed settings, generated CRUD, typed events, project-wide middleware, cache backends (`MemoryCache`, `DatabaseCache`, `RedisCache`), outbound `HTTPClient`, W3C tracing (`TracingModule`), persistent background jobs (`Job`), a CLI, MCP servers for the application and for development, `hinoki llms` / `llms.txt` and `AGENTS.md` support for AI agents, and a built-in admin. |

## Examples

Six self-contained projects in [`examples/`](examples/README.md), each with its own `hinoki.toml`, tests and a README with a reading order:

* [**Notes**](examples/notes/README.md) (easy): one app, one model and generated CRUD, in five minutes.
* [**Tracker**](examples/tracker/README.md) (medium): several apps with explicit dependencies, access policies, transactions, a filtered list, events, and project-wide middleware and rules.
* [**Blog**](examples/blog/README.md) (complete): tenant, login, admin, MCP, migrations, streaming, events, a rule waiver and metrics.
* [**Mailroom**](examples/mailroom/README.md) (focused): outbound email from TOML templates with typed contexts, an API-key policy, CLI preview and the `EmailTemplatesMatch` rule, with no database.
* [**Pantry**](examples/fastapi_port/README.md) (focused): a port from FastAPI, from the old OpenAPI document to a `hinoki parity` run.
* [**Library**](examples/ninja_port/README.md) (focused): the same flow for a Django Ninja application.

## Interactive API docs

With `docs_url="/docs"` (set by `hinoki new`), the app serves interactive API docs generated from the same declarations: paths, request bodies, responses and declared errors. This is the [Notes example](examples/notes/README.md); see the [OpenAPI guide](docs/openapi.md).

<p align="center">
  <img src="assets/readme/docs.png" alt="The interactive API docs of the Notes example, with POST /notes expanded to show its required JSON request body, with a title and a body, and its 201 response" width="75%">
</p>

## Admin

The optional admin is mounted explicitly, and installing or importing it never touches a database. See the [admin guide](docs/admin.md).

* **Access:** its own users, a sign-in page and per-model permissions by default; it can use your application's access policy instead.
* **Look:** four themes, each with light and dark modes.
* **Overview:** stat cards and recent records, as in the [Blog example](examples/blog/README.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/readme/admin-login-dark.png">
    <img src="assets/readme/admin-login-light.png" alt="The admin sign-in page" width="32%">
  </picture>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/readme/admin-overview-dark.png">
    <img src="assets/readme/admin-overview-light.png" alt="The admin overview with stat cards and recent posts" width="63%">
  </picture>
</p>

## Python and Rust

* **In Rust:** path matching, host, CORS and HTTPS-redirect checks, selected request parsing, schema validation and serialization, and ORM SQL compilation and execution.
* **On Kiso:** the server is part of the native extension, with no ASGI boundary, so eligible routes skip Python routing and binding. An `async def` handler whose only awaits are ORM reads and stock writes (including guarded, body and `atomic` routes) is driven from Rust without an asyncio task, and eligible generated CRUD reads and writes (including `ClaimsJWTAuth` checks and offset-paginated filtered lists) run in Rust.
* **In Python:** custom handler logic and middleware. On Granian, every request goes through the ASGI pipeline.

[Serving](docs/serving.md) and [Kiso](docs/kiso.md) document the boundary.

## Status

Tested in CI on Linux with Python 3.12–3.14. The [status page](https://hinoki.caspel.dev/dev/status/) lists what is not available yet.

The [benchmark report](docs/benchmarks.md) publishes retained measurements for 9 stack setups across 7 request types, backed by PostgreSQL on one Linux host, with the full method, the correctness checks each stack passed and the limits of the results. They cover warm loopback data on that machine and are not a general ranking or production claim.

<p align="center">
  <a href="https://hinoki.caspel.dev/dev/guides/">Guides</a> ·
  <a href="https://hinoki.caspel.dev/dev/reference/">Reference</a> ·
  <a href="examples/README.md">Examples</a> ·
  <a href="ROADMAP.md">Roadmap</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="SECURITY.md">Security</a> ·
  <a href="LICENSE">MIT license</a>
</p>
