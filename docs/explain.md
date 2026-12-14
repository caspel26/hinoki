---
status: implemented
related:
  - cli.md
  - troubleshooting.md
  - tracing.md
  - testing.md
---

# Explain an error or replay a request

`hinoki explain` answers two questions: what does this error code mean and where
does it come from, and what did this request do. It can also turn a recorded
request into a pytest case.

```sh
hinoki explain name_taken --source notes          # an error code
hinoki explain 5c1e0a2f --journal .hinoki/journal.jsonl   # a request
hinoki explain 5c1e0a2f --as-test --app notes.main:app    # a replay test
```

Nothing is served, no database is opened and an existing file is never
overwritten.

## An error code

The meaning and the fix come from the same catalogue as the `explain_error`
tool of [`hinoki mcp`](dev-mcp.md). `raised at` lists the Python lines that
quote the code, searched in the Hinoki package and in every `--source DIR`
(repeat the option for your own code; code that is not in the catalogue is
still reported if a source quotes it). At most eight sites are shown, the lines
that mention `code` first. `--json` prints the same data.

## The journal

The journal records what each request did. It is **off by default** and nothing
in the server enables it: you give a `Journal` to a test client.

```python
from hinoki import Hinoki, http
from hinoki.journal import Journal
from hinoki.testing import SyncClient


@http.get("/ping")
def ping() -> dict[str, bool]:
    return {"ok": True}


log = Journal()  # or Journal(path=".hinoki/journal.jsonl") to also dump to a file
with SyncClient(Hinoki(include=[ping]), journal=log) as client:
    reply = client.get("/ping")
entry = log.get(reply.headers["x-request-id"])
assert entry is not None and entry.status == 200
```

`ASGIClient` takes the same `journal=` argument. The journal keeps the newest
`max_entries` requests in memory (default 200); each request keeps at most 200
events, and the number left out is in `dropped`. With `path`, each finished
request is also appended as one JSON line to a file that rotates at about 1 MiB
(one older generation is kept), so the file holds at most about 2 MiB.

Per request an entry holds:

| Field | Content |
| --- | --- |
| `request_id`, `method`, `path`, `query`, `route`, `status`, `duration_ms` | The request line, the matched route (path and handler name) and the answer. The id is the one in the response header. |
| `error` | The error `code` and message of an error answer. |
| `validation` | For a `422`, each problem as `source` (`body`, `query`, `path`, `header`), `loc` and `kind` (the validation code, such as `type` or `required`). The source of a field is taken from the OpenAPI document and is best effort: an unknown one is reported as `body`. |
| `events` | In order, with milliseconds since the request began: `sql` (the statement text with quoted literals masked, the number of parameters and whether it is a write), `tx` (`begin`, `savepoint`, `release`, `rollback_to`, `commit`, `rollback`, with the exception class that rolled back), `guard` and `effect` (see below). |
| `sql_statements`, `writes`, `transaction`, `effects`, `failed_effects` | Counts, `committed`, `rolled_back` or `none` for the last outermost transaction, and the number of external calls and how many failed. |
| `request` | The sanitized headers and JSON body, and `body_state`: `captured`, `none`, `too_large` (over 16 KiB), `not_json`. |

### Guards and external calls

Two more event kinds answer "why this status" and "what happened outside the
database":

* `guard` is the verdict of each check in the order it ran: `policy` (allowed
  host, CORS, HTTPS), `session`, `authentication`, `rate_limit`, `negotiation`,
  `binding` (the 422) and `handler`. A refusal carries the status and error
  code, such as `refused 401 unauthorized`; the guards before it are `passed`.
* `effect` is one call to Redis, with the operation (`set`, `publish`, ...), the
  key or channel, `ok`, and for a failure the error class and `cause`. A `set`
  also has `bytes` and `ttl_ms`. Keys and channels are masked: a segment that
  looks like an identifier, a long number or a token becomes `*`. Values are
  never stored.

The events share one clock, so the order shows what committed before what
failed. A request that saves a row, writes Redis and fails to publish reads:

```text
guard authentication: passed
guard negotiation: passed
guard binding: passed
sql write INSERT INTO certificates (session, pem) VALUES (?, ?)  [2 params]
tx commit
redis set certs:user-*:* bytes=21 ttl_ms=120000 ok
redis publish notify:user-*:* bytes=2 FAILED CacheUnavailable
guard handler: refused (503 storage_unavailable)
```

The row and the key stay and no notification was sent, so the 503 does not
mean nothing happened. For a call to another service, record it from your own
code:

```python
from hinoki import journal

journal.note_effect(
    "billing", "charge", "/v1/charges", error=None, detail={"bytes": 120}
)
```

Authentication headers named `*-key`, `*-auth`, `*-session` or `*-sid` are
redacted like `authorization`.

### What is sanitized

Secrets never reach the journal. A header whose name or value is sensitive
(`authorization`, cookies, tokens, API keys) keeps only its name. Body and query
keys that look like secrets (password, token, secret, API key, credential,
signature, card number and similar) become `synthetic-secret`. In every string,
emails become `user@example.test`, runs of nine or more digits become zeros and
token-like strings of 32 or more characters become `synthetic-token`. Text is cut at 200
characters and containers at 50 items and six levels. SQL parameter **values**
are never stored.

Other free text a client sent (a name, say) is kept as it is, because the replay
needs it. Use the journal in tests and development, never in production.

## A request

`hinoki explain ID` prints the request, its route, the transaction outcome, a
timeline of the SQL statements and transaction events, the validation problems
and, for an error, the catalogue meaning and fix. `ID` is the request id or any
part of at least eight characters that matches one request (ids of one worker
share their start, so use the end). `--json` prints the entry. The file is
`--journal PATH` (default `.hinoki/journal.jsonl`).

## Replay as a test

`--as-test` writes a pytest module with one case. It builds the application
with `--app module:app` (or the project's application), sends the recorded
method, path, query, sanitized headers and body with `SyncClient`, and asserts
the recorded status and error code. `--output` names the file (default
`tests/test_replay_<id>.py`); the command refuses to overwrite an existing file,
and warns when the project's pytest `python_files` would not collect the name.

The journal keeps the `Host` header, the names of the cookies (their values are
redacted) and every header that is not a secret, so a tenant header such as
`x-tenant` reaches the replay. The case sends `host`, `cookie` as
`session=synthetic-session` and the tenant header as recorded, which is what a
host-based tenant or an `allowed_hosts` check needs to reproduce the answer.

`--check module:function` adds a call `function(reply)` at the end of the case.
Put the project's own assertions there: rows in the database, the key and TTL in
Redis, the calls your fake HTTP service recorded.

Redacted values are replaced by synthetic ones (`Bearer synthetic-token`,
`synthetic-<header>`). When the journal has no body (`too_large`, `not_json`),
the case sends a minimal valid body derived from the operation's OpenAPI schema
and says so in its docstring; when the schema gives none, it sends no body.

The case is a starting point, not a recording: it replays against whatever data
your test database holds. Seed the rows the original request met (a `409` needs
the existing row, a `404` needs its absence). A derived body is valid, so it may
not reproduce a recorded `422`.

## Limits

* Only a journaled client records. The development server (Kiso) does not: its
  `server.recent_requests` file has no request id, so a request there cannot be
  explained by id; match it by `trace_id` when [tracing](tracing.md) is on.
* SQL is seen where Python issues it (`afetch`, `aexecute`, model and page
  fetches, `db.atomic` scopes). SQL that Rust runs without Python, as the
  native CRUD lanes do, is not seen; neither are the statements of the
  transaction commands themselves.
* Redis calls are recorded (see below) only for `RedisCache`; the memory and
  database caches, and calls your own code makes to other services, appear only
  when it calls `hinoki.journal.note_effect` itself.
* Statement timings are not recorded, only the offset at which each started.
* Streamed responses (`client.stream`) and requests that fail before an answer
  exists are not journaled.
* A plain `def` handler runs on a worker thread that copies the request's
  context, so its events reach the entry too; the tests cover this with a
  note, and the end-to-end cases use `async` handlers.
