# ADR 0013 — S3-compatible storage with an own SigV4 signer

Status: Accepted · 2026-12-14

**Context.** `FileStorage` has a memory and a local-disk backend. Applications that run several hosts need an object store with the S3 API (AWS S3, MinIO and other compatible servers). The choices were a library (`boto3`, or `aioboto3`/`aiobotocore` for asyncio) or our own request signing over the outbound HTTP client of [ADR 0010](0010-outbound-http.md).

**Decision.** `hinoki.s3.S3FileStorage` signs its requests itself with AWS Signature Version 4 (`hmac` through `core.hmac_sha256_hex`, `hashlib.sha256` for payloads) and sends them with an `HTTPClient`. No dependency is added, optional or not: `dependencies = []` stays empty and there is no extra.

1. **Why not a library.** `boto3` is synchronous and brings its own thread pool, connection pool, retry and credential chain; `aioboto3` pins `botocore` versions and creates a client per event loop. Neither follows the bounds of [ADR 0002](0002-resource-ownership-per-worker.md) and [ADR 0003](0003-bounded-sync-executor.md) (one worker-owned client, bounded queues and timeouts), and either would put secrets and keys into exception text and logs that Hinoki cannot redact. The subset needed here is small: PUT, GET with `Range`, HEAD, DELETE and query-string presigning of one object.
2. **One client per worker (plus standalone context managers).** The `HTTPClient` is created in `S3FileStorage.start()` (called by `FileStorageModule`'s lifespan) and closed in `close()`. Constructing the storage or importing the module does no I/O and opens no socket. For standalone scripts outside a Hinoki worker or `app.blocking()`, `S3FileStorage` provides `__aenter__`/`__aexit__` and `__enter__`/`__exit__`, where the sync context manager owns a dedicated background loop thread for `start()`, `close()`, and the blocking twins.
3. **Bounds.** Every call has a connect and a total timeout from `S3Settings`; uploads and reads are limited by `max_file_bytes`; reads and streamed downloads use ranged GETs, so the response size is bounded by the request, and `max_response_bytes` is set as a second guard.
4. **Errors.** HTTP statuses and transport failures become `StoredFileNotFound`, `StorageAccessDenied`, `StorageUnavailable` or `StorageError`. Messages are fixed text: never a key, URL, payload, header or credential.
5. **Presigned URLs** are computed locally (no I/O) with an expiry that defaults to `presign_default_seconds` and never exceeds `presign_max_seconds` (itself at most the 7 days S3 allows). A presigned PUT cannot enforce a size: S3 would need a POST policy, which is not offered.

**Consequences.** Hinoki owns a small SigV4 implementation and its tests, including the published AWS example vector, and a live check against MinIO. Only path-style and virtual-hosted addressing with static credentials (and an optional session token) are supported: no IAM role discovery, no SSE-KMS or SSE-C, no multipart upload to S3 (an upload is one PUT of at most `max_file_bytes`), no object versioning and no total quota. Signing runs in Python; the transport, TLS and pool run in Rust.

**Alternatives.** `boto3` behind an extra in a thread pool (bounded, but the error and secret handling above, and a heavy dependency tree); `aioboto3` (async, but per-loop clients and unbounded internals); a Rust SigV4 and S3 client in a new crate (consistent with the owner's direction to move work into Rust, and the natural next step if signing shows up in profiles).

**Revisit when** an application needs IAM role credentials, S3 multipart upload for files larger than memory, or the signing cost is measured to matter.
