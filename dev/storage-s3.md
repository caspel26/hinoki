# Store files in S3-compatible storage

`S3FileStorage` is a `FileStorage` backend for AWS S3, MinIO and other servers
that speak the S3 API. It needs no extra package: requests are signed with
AWS Signature Version 4 by Hinoki and sent by its HTTP client
(ADR 0013). Handlers use the same
`FileStorage` methods as in [Store uploaded files](https://hinoki.caspel.dev/dev/storage.md).

<!-- doctest: skip reason="needs S3 settings and a bucket" -->
```python
from hinoki import Hinoki, Schema, http
from hinoki.http import UploadedFile
from hinoki.http.response import Response
from hinoki.s3 import S3FileStorage, S3Settings
from hinoki.settings import AppSettings
from hinoki.storage import FileStorage, FileStorageModule


class Config(AppSettings):
    s3: S3Settings


class UploadResult(Schema):
    key: str
    size: int


@http.post("/documents", status=201)
async def upload(document: UploadedFile, storage: FileStorage) -> UploadResult:
    saved = await storage.asave(document)
    return UploadResult(key=saved.key, size=saved.size)


@http.get("/documents")
async def download(key: str, storage: FileStorage) -> Response:
    return await storage.open_response(key)


config = Config.load(prefix="APP_")
app = Hinoki(
    include=[upload, download],
    settings=config,
    modules=[FileStorageModule(S3FileStorage(config.s3))],
)
```

## Settings

Set them as `APP_S3__BUCKET`, `APP_S3__REGION`, `APP_S3__ENDPOINT` and so on (see
[settings](https://hinoki.caspel.dev/dev/settings.md)). The credentials are secrets: give
`APP_S3__ACCESS_KEY_ID` and `APP_S3__SECRET_ACCESS_KEY` in the environment or as
`APP_S3__SECRET_ACCESS_KEY_FILE`; they are shown as `**********` in `repr`, as `***` in `describe()`
and `explain()`, and never appear in an error.

| Setting | Default | Meaning |
| --- | --- | --- |
| `bucket` | required | Bucket name |
| `access_key_id`, `secret_access_key` | optional | Static credentials (secrets); when omitted, `DefaultCredentialChain` resolves credentials lazily |
| `session_token` | none | Temporary credentials' token (secret) |
| `region` | `us-east-1` | Signing region |
| `endpoint` | AWS | Base URL of a compatible server, such as `http://127.0.0.1:9000` or `https://gateway.example.test/s3` |
| `path_style` | on with `endpoint` or dotted bucket | `https://host/bucket/key` instead of `https://bucket.host/key` (`path_style=False` is rejected for IP endpoints) |
| `dualstack` | `false` | Use `s3.dualstack.{region}.amazonaws.com` when no `endpoint` is set |
| `allow_insecure` | `false` | Needed for an `http` endpoint off the loopback |
| `prefix` | empty | Prepended to every object name, lowercase segments ending in `/` |
| `max_file_bytes` | 10 MiB | Per-object limit for single-PUT writes and reads |
| `chunk_bytes` | 1 MiB | Size of one ranged read when streaming (64 KiB to 64 MiB) |
| `multipart_part_bytes` | 8 MiB | Part size for streaming multipart uploads (5 MiB to 512 MiB) |
| `multipart_concurrency` | 4 | Concurrent part uploads per stream (1 to 16) |
| `multipart_threshold_bytes` | 16 MiB | Body size above which `asave`/`save` switches to multipart (bounded by `max_multipart_bytes`) |
| `max_multipart_bytes` | 5 GiB | Total size limit for `asave_stream`/`save_stream`, `astream` and `open_response` |
| `connect_timeout`, `timeout` | 5 s, 30 s | Connect time and whole-request time (more than 0, at most 3600) |
| `retries` | 2 | Total attempts per idempotent request (1 to 10; standard backoff with jitter on `408`, `429`, `5xx`, `RequestTimeout`, `SlowDown`, `InternalError`, `ServiceUnavailable`, `Throttling`, `ThrottlingException` and transport/timeout failures) |
| `retry_base_delay`, `retry_max_delay`, `retry_deadline` | 0.1 s, 5 s, 30 s | Exponential backoff bounds and total retry deadline |
| `max_connections` | 16 | Pool size per worker (1 to 64) |
| `presign_default_seconds`, `presign_max_seconds` | 900, 3600 | Default and maximum URL/POST lifetime (at most 604800) |
| `profile`, `role_arn`, `role_session_name`, `external_id`, `sts_endpoint`, `use_imds`, `imds_endpoint` | none / `true` / `http://169.254.169.254` | Optional profile, STS `AssumeRole` and IMDSv2 settings |

Importing the module or building `S3FileStorage` does no I/O. The module's
lifespan calls `start()` in each worker, which opens the single HTTP client for
that worker's event loop, and `close()` at shutdown. Standalone callers can open
the client with `async with S3FileStorage(config.s3) as storage:` or, for sync
scripts, `with S3FileStorage(config.s3) as storage:`. A request before `start()`
raises `StorageUnavailable` (presigning works without `start()` for static,
environment and profile credentials; network credential providers such as ECS,
IMDSv2 and STS require `start()` or `apresign_*`).

### Path-prefixed endpoints

`S3Settings.endpoint` accepts an unambiguous path prefix such as `https://gateway.example.test/s3` (or with a single trailing `/`) for both path-style (`https://gateway.example.test/s3/bucket/key`) and virtual-hosted (`https://bucket.gateway.example.test/s3/key`) addressing. Each segment must contain only unreserved ASCII characters (`[A-Za-z0-9._~-]+`) and is kept verbatim in both the request URL and the SigV4 canonical URI. Empty segments (`//`), `.` or `..` segments, percent-encoded characters (`%`), spaces, backslashes, non-ASCII characters, queries, fragments and paths on `sts_endpoint` are rejected.

## Operations

- `asave(file_or_bytes, ...)` and `aput_object(key, data, ...)` (sync: `save`, `put_object`) upload an object with optional `content_type`, `cache_control`, `content_disposition`, `metadata`, `tags`, `acl`, `sse` (`"AES256"` or `"aws:kms"` with `sse_kms_key_id`), `storage_class` and `checksum_sha256=True` (verified against the reply header).
- `asave_stream(source, ...)` / `save_stream(source, ...)` upload an async iterator, sync iterator or `BinaryIO` in bounded multipart chunks with bounded concurrency, a total size limit (`max_multipart_bytes`) and automatic abort on failure (including failures during the first part flush, unblocking sync producers immediately). Low-level `acreate_multipart_upload`, `aupload_part`, `acomplete_multipart_upload`, `aabort_multipart_upload` and `alist_parts` (plus sync twins) are also available. `acomplete_multipart_upload` is not retried automatically because `CompleteMultipartUpload` consumes the `uploadId` on success and a blind retry after an ambiguous failure can return `NoSuchUpload`.
- `alist_objects(...)` / `list_objects(...)` iterate objects matching `prefix` and `delimiter` across pages (`alist_objects_page` / `list_objects_page`).
- `ahead_object(key)` / `head_object(key)` return `ObjectMetadata` (size, content type, ETag, `last_modified`, user metadata, `version_id`, `storage_class`, `sse`).
- `acopy_object(source_key, dest_key, ...)` / `copy_object(...)` copy within or across buckets (`source_bucket`, `metadata_directive`).
- `adelete_objects(keys)` / `delete_objects(keys)` delete in batches of up to 1000 objects.
- `aread(key, max_bytes=...)` asks for at most the limit plus one byte, so a
  larger object raises `FileTooLarge` without being downloaded.
- `astream(key, chunk_bytes=...)` is an async iterator of ranged pieces. The
  size is checked before the first piece, and a change of the object while
  streaming (checked with `If-Match`) fails the stream.
- `open_response(key)` returns a `Stream` with the stored content type,
  `Content-Length` and the same download-header rules as other backends.
- `aexists(key)` is a HEAD. `adelete(key)` is a HEAD followed by a DELETE and
  returns whether the object existed; it is not atomic, because S3 answers `204`
  for a missing key.
- `adelete_object(key)` / `delete_object(key)` sends a single `DELETE` request
  without a prior `HEAD` and returns `None`. It works with delete-only
  credentials (no `s3:GetObject` / `HEAD` permission), treats `204` on a missing
  key as absence (`None`), and uses the same `RetryPolicy` for `DELETE`
  (retrying `408`, `429`, `5xx`, retryable S3 XML error codes and transport/timeout
  failures, while raising `StoredFileNotFound`, `StorageAccessDenied` or
  `StorageError` without retrying on `404`, `401`/`403` or `400`).
- Bucket and object admin (async + sync twins): `ahead_bucket` / `head_bucket`, `acreate_bucket` / `create_bucket`, `adelete_bucket` / `delete_bucket`, `alist_buckets` / `list_buckets`, `aget_bucket_versioning` / `get_bucket_versioning`, `aput_bucket_versioning` / `put_bucket_versioning`, `alist_object_versions` / `list_object_versions`, `adelete_object_version` / `delete_object_version`, `aget_object_tagging` / `get_object_tagging`, `aput_object_tagging` / `put_object_tagging` and `adelete_object_tagging` / `delete_object_tagging`.
- `save`, `read`, `exists`, `delete` and every other sync twin work in
  `def` handlers and `with app.blocking():` (running on the worker's loop) and in
  plain scripts inside `with S3FileStorage(config.s3) as storage:` (running on a
  dedicated background loop thread owned by the storage). Calling a blocking twin
  on a running event loop raises `RuntimeError`.

### Examples

A plain script, sync, with credentials from the environment and a prefix so
every object stays under `reports/`:

<!-- doctest: skip reason="needs a reachable S3 bucket" -->
```python
from hinoki.s3 import S3FileStorage, S3Settings

settings = S3Settings(bucket="media", region="eu-west-1", prefix="reports/")

with S3FileStorage(settings) as storage:
    with open("big-export.csv", "rb") as source:
        saved = storage.save_stream(source, content_type="text/csv")
    print(saved.key, saved.size)

    for obj in storage.list_objects(prefix="2026/"):
        print(obj.key, obj.size)

    storage.copy_object(saved.key, "archive/export.csv")
    storage.delete_objects([saved.key])
```

The same calls exist as `async` methods inside a handler or an
`async with S3FileStorage(...)` block:

<!-- doctest: skip reason="needs a reachable S3 bucket" -->
```python
async with S3FileStorage(settings) as storage:
    saved = await storage.asave_stream(chunks())  # async iterator of bytes
    meta = await storage.ahead_object(saved.key)
    async for obj in storage.alist_objects(delimiter="/"):
        ...
```

Against MinIO, point `endpoint` at it and use static keys:

<!-- doctest: skip reason="needs a running MinIO" -->
```python
settings = S3Settings(
    bucket="media",
    endpoint="http://127.0.0.1:9000",
    access_key_id="minioadmin",
    secret_access_key="minioadmin",
)
```

## Presigned URLs and POST

`presign_get` (with optional `response_content_disposition` and `response_content_type`), `presign_put`, `presign_head`, `presign_delete` and `presign_post` (returning `PresignedPost` with a base64 policy, signature and `content-length-range` conditions) are S3-specific methods, so handlers that use them inject `storage: S3FileStorage` (which `FileStorageModule` provides alongside `FileStorage`):

<!-- doctest: skip reason="fragment: http is defined outside this block" -->
```python
@http.post("/documents/presign")
def create_upload_url(storage: S3FileStorage) -> dict[str, object]:
    upload = storage.presign_put(content_type="image/png", expires=300)
    return {
        "url": upload.url,
        "key": upload.key,
        "headers": dict(upload.headers),
        "expires_at": upload.expires_at,
    }


@http.get("/documents/presign")
def create_download_url(key: str, storage: S3FileStorage) -> dict[str, str]:
    download = storage.presign_get(key, expires=300)
    return {"url": download.url}
```

A browser form upload uses `presign_post`:

<!-- doctest: skip reason="fragment: storage is created at startup" -->
```python
post = storage.presign_post(
    content_type="image/png", max_content_length=2_000_000, expires=300
)
# post.url is the form action; send post.fields plus the file as multipart/form-data
```

By default, `presign_post` emits title-cased AWS field names (`Policy`, `X-Amz-Algorithm`, `X-Amz-Credential`, `X-Amz-Date`, `X-Amz-Security-Token`, `X-Amz-Signature`) and validates `content_type` as a strict lowercase media type (`content_type_mode="media_type"`). Pass `field_casing="lower"` for lowercase form fields (`policy`, `x-amz-*`) and `content_type_mode="header"` to preserve caller casing, parameters (such as `text/plain; charset=utf-8`), or legacy ASCII header tokens while still rejecting empty/whitespace strings, values over 255 characters, control characters (`< 0x20`), `DEL` (`0x7f`), and non-ASCII bytes. Any legacy caller passing non-ASCII or control characters in `Content-Type` must sanitize or map the value to an ASCII media type before signing.

Presigning is computed locally and makes no request. `expires` is in seconds, defaults
to `presign_default_seconds` and must not exceed `presign_max_seconds`
(`ValueError` otherwise). `presign_put` generates a key unless you pass one;
with `content_type` (which must be a valid media type, or `ValueError` is
raised) the client must send that exact `Content-Type`, listed in
`headers`. S3 does not enforce a size on a presigned PUT, so
treat the uploaded object as untrusted until you check it. A URL is a
credential: it is hidden from `repr` and must not be logged. URLs are valid
until they expire; the server cannot revoke them.

## Errors

| Situation | Error |
| --- | --- |
| Missing object (`404`) | `StoredFileNotFound` (404) |
| Credentials refused or no permission (`401`, `403`) | `StorageAccessDenied` (500) |
| Timeout, connection failure, `408`, `429`, `5xx` | `StorageUnavailable` (503) |
| Object or write over the limit | `FileTooLarge` (413) |
| Any other S3 refusal | `StorageError` (500) |
| Key that is not an opaque storage key | `InvalidStorageKey` (400) |

Messages are fixed text: no key, URL, header, reply body or credential. S3 also
answers `403` for a missing key when the credentials may not list the bucket, so
`aexists` can raise `StorageAccessDenied` in that setup; grant `s3:ListBucket`.

## Credentials

When `access_key_id` and `secret_access_key` are omitted, `S3FileStorage` uses `DefaultCredentialChain` lazily (no I/O at import or construction): static, environment variables (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` and `*_FILE`), OIDC web identity (`AssumeRoleWithWebIdentity`), shared `~/.aws/credentials` and `~/.aws/config` profiles (`AWS_PROFILE`), container credentials (ECS relative/full URI) and EC2 IMDSv2, plus `AssumeRole` via STS. Unconfigured providers are skipped, but a failure from an explicitly configured provider (such as an OIDC STS timeout, ECS endpoint error, explicit `profile`/`AWS_PROFILE`, or configured `role_arn`) propagates instead of falling back to a later provider such as IMDSv2. Self-referential or cyclic `source_profile` chains are rejected with `StorageAccessDenied`. Network credentials are cached and refreshed before expiration under an async lock, and secrets are wrapped in `Secret`.

## Limits

The backend is checked against MinIO in the test suite; the AWS, IMDSv2 and STS credential providers are tested against in-memory fakes and have not been run against live AWS. Keep application authorization on your routes: storage does not know who owns a key.
