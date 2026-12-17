# Library: a port from Django Ninja

A focused example: porting a small Django Ninja application (a library of books)
with the `django-ninja` [porting profile](../../docs/porting-profiles.md). It follows
[Migrating from Django Ninja](../../docs/migrating-from-django-ninja.md): the old
application, its OpenAPI document, `hinoki import openapi`, handlers completed by
hand and `hinoki parity` against the old server. There is no database.

Two honest limits. Django and django-ninja are not dependencies of Hinoki, so
`openapi.json` was written by hand in the shape Django Ninja exports (it is not a
real export) and `old_app/api.py` is source to read that no test imports. For the
same reason the "old server" that parity asks is [`ninja_standin/`](ninja_standin),
a standard-library program that replays the old answers: it shows the workflow and
proves nothing about Django Ninja. In a real port you export the document from the
running application and point `--ref` at it.

## Read it in this order

| # | File | What to see |
| --- | --- | --- |
| 1 | [`old_app/api.py`](old_app/api.py) | The application being ported (reference only, never run) |
| 2 | [`openapi.json`](openapi.json) | The exported OpenAPI document, committed as a static fixture |
| 3 | [`ninja_port/hinoki-import.json`](ninja_port/hinoki-import.json), [`routes.py`](ninja_port/routes.py), [`schemas.py`](ninja_port/schemas.py) | What `hinoki import openapi --profile django-ninja --verify` wrote |
| 4 | [`ninja_port/api/books.py`](ninja_port/api/books.py) | The handlers completed by hand, with what was changed from the stubs (see below) |
| 5 | [`ninja_port/security.py`](ninja_port/security.py), [`errors.py`](ninja_port/errors.py) | The bearer check with a synthetic token and the 404 with the old text |
| 6 | [`ninja_port/library.py`](ninja_port/library.py), [`main.py`](ninja_port/main.py) | An in-memory resource owned by a module, and `Hinoki(profile=ninja.PROFILE)` |
| 7 | [`ninja_port/rules.py`](ninja_port/rules.py) | Listed in `hinoki.toml`: every route names an access policy |
| 8 | [`parity.toml`](parity.toml) | The catalogue; the profile reproduces the old answers, so no difference is listed |
| 9 | [`ninja_port_tests/`](ninja_port_tests) | The port against the document, in the profile's error format, and the parity run against the stand-in |

## What was changed after the import

- `atomic=True` on the `POST` was removed: the importer adds it to every write, and
  an application without a `Database` module refuses to start with it.
- The two `GET` routes have `access=Public(...)`, as the old API had no `auth=`.
- `limit` and `offset` are plain parameters with `Field(...)` instead of the
  generated `Query[...]` schema, and the body parameter is named `payload` like the
  old view's: parameter names appear in the 422 `loc` (`["body", "payload", "pages"]`).
- `security.py` and `errors.py` got their real bodies, so
  `hinoki import openapi --check` reports them as edited conflicts, as expected.
- Paging is done by hand (`Library.page`) with the bounds the document declares
  (`limit` at least 1, default 100; `offset` at least 0). The profile's
  `ninja.LimitOffset` is the alternative when the old view used `@paginate`.

## Run

From this directory (`examples/ninja_port`). The import was run once, from here:

```sh
uv run hinoki import openapi openapi.json --output ninja_port --package ninja_port --profile django-ninja --verify
uv run hinoki parity init --from-openapi openapi.json --output parity.toml   # a starter; refuses to overwrite
uv run hinoki check
```

Parity needs the two servers. In three terminals, from this directory:

```sh
uv run python -m ninja_standin.server --port 8000     # the stand-in of the old API
uv run hinoki dev --port 8100                         # the port
export LIBRARY_TOKEN=demo-token                       # synthetic
uv run hinoki parity run parity.toml --ref http://127.0.0.1:8000 --cand http://127.0.0.1:8100 --allow-mutations
```

The expected result is `10 cases: 10 equal, 0 diverged, 0 expected, 0 fixed, 0
skipped, 0 error`. Start both servers fresh for each run: they keep their data in
memory, so a second run sees the book created by the first.

The tests run with the repository's `uv run pytest`, or alone with
`uv run pytest examples/ninja_port/ninja_port_tests`.
