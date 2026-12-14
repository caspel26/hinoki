# Compare two servers with `hinoki parity`

`hinoki parity` sends one catalogue of requests to a reference server and a candidate server and compares the answers: status, headers and body, with JSON compared by structure, type and key order. It is for porting an API to Hinoki, or for checking that a refactor did not change what clients see. The network I/O is the native [HTTP client](https://hinoki.caspel.dev/dev/http-clients.md); the command is plain developer tooling and sits on no request path.

```sh
hinoki parity run parity.toml --ref http://127.0.0.1:8000 --cand http://127.0.0.1:8100 \
       --report parity.json --matrix parity.md
hinoki parity init --from-openapi spec.json --output parity.toml
```

Only `GET` cases run by default. Every request is sent once to each side (reference first, then candidate), with `follow_redirects=False` and no retry, so a divergence is never retried away and a redirect response is itself compared.

## The catalogue

A catalogue is a TOML file (or JSON with the same structure; YAML is refused). It is data: nothing in it is executed, and unknown keys are errors.

```toml
version = 1

[defaults]
headers = { host = "tenant.example.test" }
timeout = 15                                  # seconds, 1-120

[headers]
ignore = ["date", "server", "x-request-id", "content-length", "connection", "keep-alive", "transfer-encoding"]
# compare = ["content-type", "location", "allow"]    # allowlist mode instead of ignore
properties = { "x-request-id" = "present" }          # checked on each side, never compared; fails on a GET action with request_id=False

[[case]]
id = "me-nominal"
source = "users module, GET /me"             # free text
method = "GET"
path = "/api/v2/user/me"
query = { fields = "id,plan" }
headers = { authorization = { env = "PARITY_TOKEN", prefix = "Bearer " } }
unordered = ["$.items"]                      # compare this array as a multiset
body_properties = { "$.id" = "uuid7", "$.created_at" = "rfc3339" }

[[case]]
id = "access-create"
method = "POST"
path = "/api/v2/accesses"
json = { browser = "firefox" }
db = { query = "select browser from accesses where user_id = $1 order by browser", params = ["019f"] }

[[divergence]]
case = "access-create"
id = "GAP-405"
reason = "the reference answers an HTML page"
aspects = ["status", "header:content-type", "body"]
```

| Case key | Meaning |
| --- | --- |
| `id` | Unique, `A-Za-z0-9_.:-`, at most 128 characters. |
| `method` | `GET`, `HEAD`, `OPTIONS`, `QUERY`, `POST`, `PUT`, `PATCH` or `DELETE`. |
| `path` | Starts with `/`; no space, `?`, `#` or control character. Parameters go in `query`. |
| `query`, `headers` | Tables of strings, numbers, booleans or `{ env = "NAME", prefix = "..." }`. |
| `json` / `body` | A JSON body (sent compactly, `content-type: application/json`) or a text body; not both. At most 1 MiB. |
| `timeout` | Seconds for this case, 1-120 (default from `[defaults]`, then 15). |
| `skip` | A reason; the case is reported `skipped` and not sent. `init` writes it for a value it cannot fill. |
| `any_key_order`, `raw` | Ignore object key order; compare the body as bytes. |
| `unordered`, `body_properties` | JSON paths (`$.a.b[0]`, `$.items[*].id`). |
| `db` | A database check (below). |

A header named `host` is sent as the `Host` header while the connection still goes to the server's URL (`RequestOptions.host` of the HTTP client); it must be a valid `host[:port]`.

### Secrets

A secret is never written in a catalogue. A header named `authorization`, `proxy-authorization`, `cookie`, `x-api-key`, `x-auth-token` or `api-key`, or a query key such as `token`, `access_token` or `password`, must be an `{ env = "NAME" }` reference; a literal value is a catalogue error. `{ env = ... }` also works inside `json` and in `db.params`. A missing or empty variable stops the run (exit 2) before anything is sent.

## What is compared

| Aspect | Rule |
| --- | --- |
| `status` | Exact. A `3xx` is compared as it is (status and `location`). |
| `header:NAME` | Names case-insensitive, values exact. Each name is compared as a sorted multiset of its values, so two `set-cookie` headers survive. Default ignore list above, or allowlist mode with `compare`. The `Expires` date of a `set-cookie` is clock noise and is compared as a marker. |
| `header-property:NAME` | The properties in `[headers].properties` hold on each side (`present`, `absent`, `uuid`, `uuid7`, `rfc3339`, `int`, `nonempty`). |
| `body` | When both content types are JSON (`application/json`, `*/*+json`) and `raw` is off: strict structural walk where `true`, `1` and `1.0` differ and big integers are exact. Otherwise the bytes (shown as text when they are UTF-8). |
| `body-key-order` | Same keys, different order (unless `any_key_order`). |
| `body-property` | A `body_properties` path fails its property on a side. For `int`, a string may have surrounding whitespace and one leading minus sign, followed by ASCII digits. |
| `body-decode` | A body declared as JSON is not valid JSON (`NaN`, `Infinity` and out-of-range numbers are refused) and the bytes differ. |
| `body-duplicate-keys` | The sets of repeated key paths differ, for example `$.a` and `$.b`. The decoder keeps the last value for each key. |
| `db`, `outbound` | Database rows and recorded outbound calls (below). |

An `unordered` path compares an array as a multiset of canonical JSON; if it is not an array on one side, that is a difference at the path. The response is capped at 8 MiB: a larger one is an `error`, never truncated.

Property checks run on both original bodies. Inside unordered arrays, the multiset compares items after omitting locations selected by property rules. For example, this compares items in any order by their other fields and checks every `id` against the UUID property.

```toml
unordered = ["$.items"]
body_properties = { "$.items[*].id" = "uuid" }
```

## Known divergences

A `[[divergence]]` names one case and the aspects allowed to differ (`header` covers every `header:*`, `body` every `body-*`). Outcomes per case:

| Outcome | Meaning |
| --- | --- |
| `equal` | Nothing differs. |
| `diverged` | A difference, or one outside the listed aspects. |
| `expected` | Listed, and it differs only within its aspects. |
| `fixed` | Listed but now equal: reported and failing, like a strict `xfail`, so a fixed divergence cannot stay listed. |
| `skipped` | `skip`, a method that needs `--allow-mutations`, or a `db` case without DSNs. |
| `error` | A transport error, a timeout on one side, the deadline or an interruption; the other side's answer is kept. |

An unknown case in a divergence, two entries for one case, a duplicate case id or an unknown aspect is a catalogue error.

## Safety

- **Methods.** Without `--allow-mutations` a catalogue with any non-`GET` case is refused (exit 2) before a request is sent; `--skip-mutations` instead leaves those cases `skipped (needs --allow-mutations)`. With `--allow-mutations` they run serially. The catalogue rejects `X-HTTP-Method-Override`, `X-HTTP-Method` and `X-Method-Override` in default and case request headers, regardless of case. To compare a deletion, declare `method = "DELETE"` and pass `--allow-mutations`. Reseeding between write cases is the caller's job.
- **Bounds.** Per-request timeout 1-120 s, whole-run `--deadline` (default 1800 s; unfinished cases become `error`), `--concurrency` 1-16 (above 1 only for GET-only catalogues without `db` or recorders), at most 10 000 cases, a catalogue file of at most 4 MiB.
- **URLs.** `--ref` and `--cand` are `http` or `https`, carry no userinfo, query or fragment and must differ.
- **Redaction.** Every output (JSON report, matrix, standard output and error, exception texts, `repr`) goes through one redactor. Values from `env` references become `[env:NAME]`, and sensitive headers become `[REDACTED]` (add more with `--redact-header NAME`). A `Set-Cookie` pair appears as `name=[redacted sha256:abcd1234]`. If the pair lacks `=`, the report shows only the redaction marker. Query keys such as `token` and `password` are masked as `[redacted]` (more with `--redact-query NAME`). DSNs become `[dsn]`, and echoed DSN passwords become `[password]` in decoded and percent-encoded form, including lowercase percent escapes. Values in a difference are cut at 300 characters.

## Database rows

Pass both `--ref-db` and `--cand-db` (or `HINOKI_PARITY_REF_DB` and `HINOKI_PARITY_CAND_DB`) to compare, for cases that carry a `db` table, the rows each server's database holds after the request. Use a role that has only `SELECT`: the guards below are defence in depth, not a substitute. Both DSNs must be the same family (SQLite, PostgreSQL, MySQL or MariaDB). Rows are read after the case's request on that side, in order unless `db.unordered = true`, with `Decimal` as text, dates as ISO 8601 and bytes as base64.

Hinoki checks the catalogue SQL before sending it to the database.

| Statement | Stopped by |
| --- | --- |
| `select 1; select 2`, a trailing `;` | the guard, when the catalogue loads (exit 2) |
| `select 1 -- x`, `/* */`, `#` comments | the guard |
| `copy ...`, `delete ...`, `update ...` (first word is not `select`/`with`) | the guard |
| `select ... into ...`, `with d as (delete ...) select ...`, `for update` | the guard (`INTO`, `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `DROP`, ... outside quotes) |
| backslashes, `?` placeholders, control characters, an unterminated string | the guard |
| `select nextval('s')`, `setval`, a function that writes | the read-only transaction (PostgreSQL), not the guard |
| calls to `set_config`, `pg_sleep`, advisory lock functions, large-object functions such as `lo_export`, and functions that run SQL given as text (`query_to_xml`, `ts_stat`, `ts_rewrite`) | the guard, including schema-qualified and quoted function names |
| `U&"..."` identifiers, such as `select U&"pg!005Fsleep" UESCAPE '!' (1)` | the guard |
| a very long query | the 5 second limit |
| more than 1000 rows | the runner (`db` difference "more than 1000 rows"), with at most 1001 rows fetched |

The list of refused functions is not exhaustive (extensions and user functions are unknown to it), so the `SELECT`-only role remains the protection. The guard is a small lexer, not a parser: it accepts one `select` or `with` statement, lets `;` and `--` appear inside quoted strings, quoted identifiers and dollar quotes, and refuses a word such as `update` even as an unquoted column name (quote it). Placeholders are `$1`, `$2`, ... and must match `params` exactly.

On PostgreSQL, MySQL and MariaDB, Hinoki wraps the query in a derived table with `LIMIT 1001`. Give the result columns distinct names, for example `SELECT a.id AS account_id, p.id AS plan_id FROM account a JOIN plan p ON p.id = a.plan_id`. Whether an inner `ORDER BY` survives this wrapping on MySQL and MariaDB is not verified: set `db.unordered = true` for cases on those servers.

The server then refuses writes itself. PostgreSQL: `SET TRANSACTION READ ONLY` and `SET LOCAL statement_timeout` in a transaction that is always rolled back. SQLite: the file is opened `mode=ro` with `query_only` and a progress handler that stops after 5 s (an in-memory database or a missing file is an error, never created). MySQL and MariaDB: `SET SESSION TRANSACTION READ ONLY` with `max_execution_time` or `max_statement_time`; this path is covered by no automated test in this repository.

## Outbound calls (optional)

A server's own outbound calls are visible only through a recorder you run next to it. With `--ref-recorder URL --cand-recorder URL` (needs `--concurrency 1`) the runner reads each URL before and after every case and compares the new calls (method, URL, headers after the ignore list, JSON or text body). A recorder answers `GET` with:

```json
{"calls": [{"seq": 1, "method": "POST", "url": "https://idp.test/token", "headers": [["content-type", "application/json"]], "body": "{}"}]}
```

Without recorders outbound calls are not compared; there is no built-in recorder.

## The report

`--report FILE` writes JSON (`version: 1`, no timestamps, so equal answers give equal bytes) and `--matrix FILE` the same table as Markdown; standard output always shows the matrix.

```json
{"version": 1, "ref": "http://127.0.0.1:8000", "cand": "http://127.0.0.1:8100",
 "totals": {"equal": 1, "diverged": 0, "expected": 0, "fixed": 0, "skipped": 0, "error": 0, "interrupted": false},
 "cases": [{"id": "me-nominal", "method": "GET", "path": "/api/v2/user/me?fields=id,plan",
            "outcome": "equal", "statuses": [200, 200], "differences": []}]}
```

| Exit | Meaning |
| --- | --- |
| `0` | Every case `equal`, `expected` or `skipped`. |
| `1` | A case `diverged`, or a listed divergence is `fixed`. |
| `2` | Usage or catalogue error (bad file, unknown divergence, missing variable, limits, refused SQL). |
| `3` | Results incomplete (an `error` case, the deadline or Ctrl-C, which writes a partial report with `interrupted: true`); wins over `1`. |

## A starter catalogue from OpenAPI

`hinoki parity init --from-openapi spec.json --output parity.toml` reads the document with the loader of [`hinoki import openapi`](https://hinoki.caspel.dev/dev/import-openapi.md) (same limits, JSON only) and writes one case per `GET` operation, `id = operationId`. Required path and query parameters take their `example`, `examples` or `default` when it is a scalar; otherwise (and for required header and cookie parameters) the case is written with a `skip` that names the value. It never writes a non-GET case and never overwrites an existing file.

## From a test

The engine is a library, so a reseeding fixture of your own can sit between write cases:

<!-- doctest: skip reason="needs the parity.toml of a ported project" -->
```python
from hinoki.parity import Catalogue, Runner

catalogue = Catalogue.load("parity.toml")


@pytest.mark.parametrize("case", catalogue.cases, ids=lambda c: c.id)
async def test_same_answer(case, reseeded):
    async with Runner(
        ref=REF, cand=CAND, catalogue=catalogue, allow_mutations=True
    ) as runner:
        result = await runner.arun_case(case)
    assert result.ok, result.explain()
```

`result.ok` applies the strict rule above: a `fixed` divergence fails. `Runner.arun_all()` runs the whole catalogue and returns the same `Report` the command writes. Following the `a` prefix convention, `arun_case` and `arun_all` are awaitable and need `async with Runner(...)`; the bare `run_case` and `run_all` are blocking twins for plain sync code that open their own clients and event loop (they refuse to run on a running loop).

## See also

- [HTTP clients](https://hinoki.caspel.dev/dev/http-clients.md): the client underneath, including `host=` and `header_items`.
- [Import an OpenAPI document](https://hinoki.caspel.dev/dev/import-openapi.md)
- [Command line](https://hinoki.caspel.dev/dev/cli.md)
