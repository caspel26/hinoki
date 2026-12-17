# Pantry: a port from FastAPI

A focused example: porting a small FastAPI application (a pantry of items) with the
`fastapi` [porting profile](../../docs/porting-profiles.md). It follows the flow of
[Migrating from FastAPI](../../docs/migrating-from-fastapi.md): the old application,
its OpenAPI document, `hinoki import openapi`, handlers completed by hand and
`hinoki parity` against the old server. There is no database.

Two honest limits. FastAPI and pydantic are not dependencies of Hinoki, so
`openapi.json` was written by hand in the shape FastAPI exports (it is not a real
export) and `old_app/main.py` is source to read that no test imports. For the same
reason the "old server" that parity asks is [`fastapi_standin/`](fastapi_standin),
a standard-library program that replays the old answers: it shows the workflow and
proves nothing about FastAPI. In a real port you export the document from the
running application and point `--ref` at it.

## Read it in this order

| # | File | What to see |
| --- | --- | --- |
| 1 | [`old_app/main.py`](old_app/main.py) | The application being ported (reference only, never run) |
| 2 | [`openapi.json`](openapi.json) | The exported OpenAPI document, committed as a static fixture |
| 3 | [`fastapi_port/hinoki-import.json`](fastapi_port/hinoki-import.json), [`routes.py`](fastapi_port/routes.py), [`schemas.py`](fastapi_port/schemas.py) | What `hinoki import openapi --profile fastapi` wrote; schemas derive from the profile's `Schema` |
| 4 | [`fastapi_port/api/items.py`](fastapi_port/api/items.py) | The handlers completed by hand, with what was changed from the stubs (see below) |
| 5 | [`fastapi_port/security.py`](fastapi_port/security.py), [`errors.py`](fastapi_port/errors.py) | The bearer check with a synthetic token and the 404 with the old text |
| 6 | [`fastapi_port/shelf.py`](fastapi_port/shelf.py), [`main.py`](fastapi_port/main.py) | An in-memory resource owned by a module, and `Hinoki(profile=fastapi.PROFILE)` |
| 7 | [`fastapi_port/rules.py`](fastapi_port/rules.py) | Listed in `hinoki.toml`: every route names an access policy |
| 8 | [`parity.toml`](parity.toml) | The catalogue: cases and the differences the port accepts, each with its reason |
| 9 | [`fastapi_port_tests/`](fastapi_port_tests) | The port against the document, and the parity run against the stand-in |

## What was changed after the import

The importer writes stubs that raise `NotImplementedError`; the edits are small and
deliberate:

- `atomic=True` on the `POST` was removed: the importer adds it to every write, and
  an application without a `Database` module refuses to start with it.
- The two `GET` routes have `access=Public(...)`: the old API had no dependency on
  them, and the rule requires every route to say so.
- `limit` is a plain parameter with `Field(ge=1, le=100)` instead of the generated
  `Query[...]` schema, because the schema's parameter name would appear in the 422
  `loc` (`["query", "query", "limit"]`) while FastAPI answers `["query", "limit"]`.
- `errors=(Http422,)` was removed and the unused `Http422` deleted: the profile
  already describes and writes the 422.
- `security.py` and `errors.py` got their real bodies. A later
  `hinoki import openapi --check` reports these two files as edited conflicts; that
  is expected, the importer never overwrites an edited file.

## Run

From this directory (`examples/fastapi_port`). The import was run once, from here:

```sh
uv run hinoki import openapi openapi.json --output fastapi_port --package fastapi_port --profile fastapi
uv run hinoki parity init --from-openapi openapi.json --output parity.toml   # a starter; refuses to overwrite
uv run hinoki check
```

Parity needs the two servers. In three terminals, from this directory:

```sh
uv run python -m fastapi_standin.server --port 8000      # the stand-in of the old API
uv run hinoki dev --port 8100                            # the port
export PANTRY_TOKEN=demo-token PANTRY_BAD_TOKEN=wrong-token   # synthetic
uv run hinoki parity run parity.toml --ref http://127.0.0.1:8000 --cand http://127.0.0.1:8100 --allow-mutations
```

The expected result is `10 cases: 5 equal, 0 diverged, 5 expected, 0 fixed, 0 skipped,
0 error`. The five expected differences are listed in `parity.toml` with their
reasons (a 422 entry without the `input` key, the text of a rejected token). Start
both servers fresh for each run: both keep their data in memory, so a second run
sees the book created by the first.

The tests run with the repository's `uv run pytest`, or alone with
`uv run pytest examples/fastapi_port/fastapi_port_tests`.
