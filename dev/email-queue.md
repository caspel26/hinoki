# Queue email durably

`hinoki.mailqueue` keeps outbound email in a database table, the **email outbox**, written in the same transaction as the data that caused it, and delivers it from a separate worker process with retries. A message that was committed is not lost when the process, the SMTP server or the network fails; a message whose transaction rolled back is never sent.

The delivery guarantee is **at-least-once**, not exactly-once. [When a message can be sent twice](https://hinoki.caspel.dev/dev/email-queue.md#when-a-message-can-be-delivered-twice) says exactly when. Plain [`mail.asend`](https://hinoki.caspel.dev/dev/email.md) is unchanged and does not use the queue.

## Create the table

The table is created by an explicit migration, never at import and never from a worker's lifespan. Register the store as an app and apply it once per deployment, like the [jobs table](https://hinoki.caspel.dev/dev/jobs.md#database-table-and-skip-locked):

```sh
hinoki app add mailqueue --models hinoki.mailqueue_store.models --migrations hinoki.mailqueue_store.migrations
hinoki migrations plan mailqueue
hinoki migrations apply mailqueue
```

The initial migration creates one `hinoki_email_outbox` table (plus an index). Times in it are Unix milliseconds. The `message_json` column is a [long text column](https://hinoki.caspel.dev/dev/models.md#long-text-columns): `text` on SQLite and PostgreSQL, `LONGTEXT` on MySQL and MariaDB, where `text` holds only 64 KiB. The package ships `0001-initial.sql` and `0001-initial.mysql.sql`, and `hinoki migrations apply` runs the MySQL file on MySQL and MariaDB (see [dialect-specific files](https://hinoki.caspel.dev/dev/migrations.md#dialect-specific-files)), so the commands above need no change on any of the four backends.

On MySQL and MariaDB, `0002-key-collation` makes the unique key case-sensitive. Run `hinoki migrations apply mailqueue` for existing outboxes too. The same migration leaves PostgreSQL and SQLite tables unchanged.

## Enqueue in the transaction

<!-- doctest: skip reason="needs the hinoki_email_outbox table migrated" -->
```python
# notes/apps/accounts/operations.py
from hinoki import db, mail
from hinoki.mailqueue import EmailQueue

outbox = EmailQueue()


async def invite(address: str) -> None:
    async with db.atomic():
        invite_row = await Invite.acreate(InviteIn(email=address))
        await outbox.aenqueue(
            mail.Message(
                to=(address,),
                sender="noreply@example.com",
                subject="You are invited",
                text="Join us.",
            ),
            idempotency_key=f"invite:{invite_row.id}",
        )
```

`aenqueue` (and `enqueue` in sync code) writes one row with the caller's database, in the active transaction: a commit keeps it and a rollback drops it, so there is no message for an invitation that was never saved. Outside a transaction the row is committed at once.

Pass `EmailQueue(settings.email)` to use the worker's default sender, message ID domain and limits. Without settings, supply a `sender` on each message. Before writing a row, `aenqueue` runs the mailer's address, header and body checks and renders the MIME message to check its final size. For example, `to=("invalid",)` raises `EmailError` without storing a message. The worker renders the message again at delivery. Only then can the SMTP server reject a recipient.

A handler can also take the queue as a resource: install `EmailQueueModule(outbox)` (`modules=[EmailQueueModule(outbox)]`) to get the `EmailQueue` as a resource. The module only provides the queue; it starts no worker and creates no table.

### Idempotency key

`idempotency_key` (at most 128 characters) makes an enqueue repeatable: when the table already holds that key, nothing is written and the existing entry is returned, whatever its state (`pending`, `sending`, `sent` or `dead`). Keys such as `invite:aB` and `invite:ab` are distinct. The key is unique in the table, so two concurrent enqueues of one key leave one row. Keys live as long as their rows: `apurge` removes old `sent` rows (or `dead` ones with `statuses=`) and frees their keys. A key prevents a duplicate *enqueue*; it does not make delivery exactly-once.

### Bounds

| Option | Default | Meaning |
| --- | --- | --- |
| `max_pending` | `10000` | Messages `pending` or `sending`; `aenqueue` raises `EmailQueueFull` beyond it. A soft bound: concurrent enqueuers can overshoot it by their number |
| `max_attempts` | `5` | Delivery attempts before the message is `dead`; each attempt may itself retry inside the mailer (`email.retries`) |
| `backoff_base`, `backoff_max` | `5.0`, `3600.0` | Seconds. The wait after attempt *n* is `backoff_base * 2**(n-1)`, at most `backoff_max`, scaled by a random factor between one half and one |
| `lease_seconds` | `300.0` | How long a claimed message belongs to its worker |
| `possibly_sent` | `"retry"` | What to do with an unknown outcome: `"retry"` or `"hold"` |
| `table` | `hinoki_email_outbox` | A plain SQL identifier |
| `delay=` on `aenqueue` | `0` | Do not send before this many seconds |

## Run the worker

```sh
hinoki mail worker --concurrency 4 --send-timeout 90 --shutdown-timeout 30
```

`hinoki mail worker [TARGET]` starts the application's module lifespan (the database and the mailer), then claims and delivers messages until `SIGTERM` or `SIGINT`. It is a separate process on purpose: nothing starts a delivery loop from a web worker's lifespan, and any number of worker processes can share one table. `EmailQueueWorker(queue, mailer, ...)` is the same loop for your own entry point (`run()`, or `run_once()` in tests).

- `--concurrency` (default `4`) bounds the sends in flight in this process.
- `--send-timeout` (default `90` s) bounds each send, and must be less than the queue's `lease_seconds`. Keep it above the mailer's `timeout` so the mailer reports its own errors first.
- `--poll-interval` (default `0.25` s) is the wait between empty polls.
- `--shutdown-timeout` (default `30` s) is the drain below.

### Claims and leases

A worker claims one ready message at a time: on PostgreSQL, MySQL and MariaDB the candidate row is selected with `FOR UPDATE SKIP LOCKED`, and on every dialect the claiming `UPDATE` only succeeds while the row is still `pending`, so two workers never hold the same message. The claim sets `status = 'sending'`, counts the attempt and takes a lease of `lease_seconds`. The worker's `ack` and `fail` only apply while it still holds the lease; a worker that lost its lease cannot overwrite the new owner's result (`lost_lease` in its stats).

If a claim fails with a database error, the loop logs the failure and waits for `poll_interval` before polling again. A failed lease scan retries at the next scan interval. The one-shot `run_once()` reports claim errors to its caller.

A worker polls for leases that ran out (its own and others') every ten seconds. Such a message was being sent by a worker that died or hung, so the outcome is unknown: it goes back to `pending` with `possibly_sent` set, or to `dead` when it has no attempts left or `possibly_sent="hold"`.

SQLite serializes writers; use PostgreSQL, MySQL or MariaDB for more than a few workers.

### Retries and the dead state

| Outcome of an attempt | Result |
| --- | --- |
| The server accepted the message | `sent`, with the `Message-ID` |
| `connect`, `timeout`, `tls`, `auth`, `busy`, `closed`, `temporary`, `protocol` | `pending` again after the backoff, `dead` when attempts run out |
| `rejected` (a permanent `5xx`), `invalid_*`, `limit_exceeded`, `template`, a stored message that cannot be read | `dead` at once: a retry cannot help |
| Outcome unknown (`possibly_sent`) | see [the next section](https://hinoki.caspel.dev/dev/email-queue.md#when-a-message-can-be-delivered-twice) |

`last_error` holds the fixed sentence of the `EmailError` (kind and reply code), never an address, subject, body or server text. Fix the cause (credentials, a recipient), then `arequeue` the dead message: it goes back to `pending` with a fresh attempt count.

### Drain on shutdown

On `SIGTERM` the worker stops claiming, waits up to `shutdown_timeout` for the sends in flight to finish and record their result, and exits. A send still running after that is cancelled and handed back at once as `pending` with `possibly_sent` set (its outcome is unknown), available immediately with no backoff, so another worker takes it without waiting for the lease. It goes `dead` instead when it has used its `max_attempts` or the queue's `possibly_sent` is `"hold"`. The process exits `0`.

## When a message can be delivered twice

The queue delivers **at least once**. A message committed to the outbox is delivered unless it goes `dead`, and a duplicate is possible exactly when the worker cannot know whether the SMTP server accepted a message. That is the same ambiguity as [`possibly_sent`](https://hinoki.caspel.dev/dev/email.md#errors-and-retries), met in three places:

1. **The worker dies after the server accepted the message and before the worker recorded it** (a kill, a crash, a power loss, or the process hitting an out-of-memory kill). The row stays `sending` until its lease expires. Then [lease reclamation](https://hinoki.caspel.dev/dev/email-queue.md#claims-and-leases) puts it back as `possibly_sent` and another worker sends it again.
2. **The connection fails after the end of the message data was written and before a reply came** (`EmailError.possibly_sent`), or the send hits `send_timeout`. The server may have queued it.
3. **The delivery succeeded but the database was unreachable when the worker recorded it** (it retries the record three times, then gives up and leaves the lease to expire, as in 1), or **a worker that lost its lease finishes a send that another worker took over**.

In every case the row's `possibly_sent` flag is `1` from then on, so you can see which messages may have a twin. A message that failed before any data was written (a refused connection, a `4xx` reply to a recipient, a TLS error) is never duplicated by a retry.

`possibly_sent` on the queue chooses between the two risks:

- `"retry"` (default): send again. No message is lost; some are delivered twice.
- `"hold"`: put the message in `dead` with `possibly_sent` set and let an operator decide (`hinoki mail queue dead`, then `requeue` it or leave it). Nothing is delivered twice by Hinoki; a message whose first send did not happen waits for a decision.

Each delivery builds the message again, so a repeated send has a new `Message-ID`. If the receiving side must deduplicate, put your own stable identifier in a header (`headers=(("X-Request-Id", key),)`).

Lowering the chance of a duplicate: keep `send_timeout` below `lease_seconds` with room to spare, so a slow but alive worker is not reclaimed, and stop workers with `SIGTERM`, not `SIGKILL`.

## Observe the queue

<!-- doctest: skip reason="needs the hinoki_email_outbox table migrated" -->
```python
stats = await outbox.astats()
# {"pending": 3, "sending": 1, "sent": 120, "dead": 0, "oldest_pending_age_ms": 1840}
queued = await outbox.aget(
    mail_id
)  # QueuedMail: status, attempt, last_error, possibly_sent, ...
dead = await outbox.adead(limit=20)
await outbox.arequeue(dead[0].id)
await outbox.apurge(timedelta(days=7))  # delete `sent` rows older than a week
```

`QueuedMail` never carries the message content or its recipients. The same from the shell:

```sh
hinoki mail queue stats [TARGET] [--format json]
hinoki mail queue dead [TARGET] [--limit 100]
hinoki mail queue requeue MAIL_ID [TARGET]
```

If the application raises `SystemExit(2)` during startup, both `hinoki mail worker` and `hinoki mail queue stats` exit with status `2`. `requeue` exits `1` when no dead message has that id. `EmailQueueWorker.stats()` returns `sent`, `retried`, `dead`, `lost_lease`, `reclaimed` and `in_flight` for one worker process. The queue exports no Prometheus metrics.

Purge old `sent` and `dead` rows yourself (`apurge`, from a [management command](https://hinoki.caspel.dev/dev/cli.md#manage) or a scheduled job): the table is not trimmed automatically.

## Test it

Use the `memory` or `console` backend for the mailer and a disposable SQLite file for the table; `EmailQueueWorker.run_once()` delivers one message. The tests in `tests/mailqueuetest.py` also show a worker process killed in the middle of a send against a fake SMTP server on the loopback, with the resulting duplicate. Never send real mail from a test.

## What the queue does not do

- No exactly-once delivery; see above.
- No scheduling beyond `delay=`, no priorities and no per-recipient queues.
- No bounce handling and no delivery tracking: `sent` means the SMTP server accepted the message.
- No Prometheus metrics, and no admin page.
- The message is stored in the table, attachments included (base64): a message can be as large as `max_message_bytes` (10 MiB by default), which is why `message_json` is a long text column; size the table for it. Treat the table with the care of the data in the messages.
