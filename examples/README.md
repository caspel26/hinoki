# Hinoki examples

Six self-contained projects, in the order to read them. Each has its own
`hinoki.toml`, its own tests and a README with a reading order; run every command
from the example's directory, where `uv` finds the repository's environment.

| Level | Example | One purpose | Application |
| --- | --- | --- | --- |
| Easy | [Notes](notes/README.md) | An API in five minutes: one app, one model, generated CRUD | `notes.main:app` |
| Medium | [Tracker](tracker/README.md) | A team project: several apps with explicit dependencies, access policies, transactions, a filtered list, events, project-wide middleware and rules | `tracker.main:app` |
| Complete | [Blog](blog/README.md) | Production wiring: tenant, login, admin, MCP, migrations, streaming, events, a rule waiver, metrics | `blog.main:app` |
| Focused | [Mailroom](mailroom/README.md) | Email templates: typed contexts, TOML files, startup checks and preview | `mailroom.main:app` |
| Focused | [Pantry](fastapi_port/README.md) | A port from FastAPI: exported OpenAPI document, `hinoki import openapi --profile fastapi`, handlers by hand and `hinoki parity` | `fastapi_port.main:app` |
| Focused | [Library](ninja_port/README.md) | A port from Django Ninja: the same flow with `--profile django-ninja` | `ninja_port.main:app` |

```sh
cd notes   # or tracker, or blog
uv run hinoki migrations apply
uv run hinoki dev
```

Mailroom has no database and needs email settings instead; see its README. The two port examples (Pantry and Library) have no database either: their READMEs show `hinoki import openapi`, `hinoki check` and `hinoki parity run` against a stand-in of the old server.

Each example's tests run with the repository's `uv run pytest`, or alone with
`uv run pytest examples/<name>/<name>_tests`.
