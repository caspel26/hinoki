---
status: implemented
---

# Store files in S3-compatible storage

`S3FileStorage` is a `FileStorage` backend for AWS S3, MinIO and other servers
that speak the S3 API. It needs no extra package: requests are signed with
AWS Signature Version 4 by Hinoki and sent by its HTTP client
(ADR 0013). Handlers use the same
`FileStorage` methods as in [Store uploaded files](storage.md).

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
[settings](settings.md)). The credentials are secrets: give
`APP_S3__ACCESS_KEY_ID` and `APP_S3__SECRET_ACCESS_KEY` in the environment or as
`APP_S3__SECRET_ACCESS_KEY_FILE`; they are shown as `**********` in `repr`,
`describe()` and `explain()`, and never appear in an error.

| Setting | Default | Meaning |
| --- | --- | --- |
| `bucket` | required | Bucket name |
| `access_key_id`, `secret_access_key` | required | Static credentials (secrets) |
| `session_token` | none | Temporary credentials' token (secret) |
| `region` | `us-east-1` | Signing region |
| `endpoint` | AWS | Base URL of a compatible server, such as `http://127.0.0.1:9000` |
| `path_style` | on with `endpoint` or dotted bucket | `https://host/bucket/key` instead of `https://bucket.host/key` (`path_style=False` is rejected for IP endpoints) |
| `allow_insecure` | `false` | Needed for an `http` endpoint off the loopback |
| `prefix` | empty | Prepended to every object name, lowercase segments ending in `/` |
| `max_file_bytes` | 10 MiB | Per-object limit for writes and reads |
| `chunk_bytes` | 1 MiB | Size of one ranged read when streaming (64 KiB to 64 MiB) |
| `connect_timeout`, `timeout` | 5 s, 30 s | Connect time and whole-request time (more than 0, at most 3600) |
| `retries` | 2 | Total attempts per request (1 to 5; retries on `502`, `503`, `504` and transport failures) |
| `max_connections` | 16 | Pool size per worker (1 to 64) |
| `presign_default_seconds`, `presign_max_seconds` | 900, 3600 | Default and maximum URL lifetime (at most 604800) |

Importing the module or building `S3FileStorage` does no I/O. The module's
lifespan calls `start()` in each worker, which opens the single HTTP client for
that worker's event loop, and `close()` at shutdown. Standalone callers can open
the client with `async with S3FileStorage(config.s3) as storage:` or, for sync
scripts, `with S3FileStorage(config.s3) as storage:`. A request before `start()`
raises `StorageUnavailable` (presigning works without `start()`).

## Operations

- `asave(file_or_bytes, ...)` sends one PUT of at most `max_file_bytes` under a
  new opaque key and stores the content type and the (percent-encoded) file
  name as object metadata. There is no total quota.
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
- `save`, `read`, `exists` and `delete` are the blocking twins. They work in
  `def` handlers and `with app.blocking():` (running on the worker's loop) and in
  plain scripts inside `with S3FileStorage(config.s3) as storage:` (running on a
  dedicated background loop thread owned by the storage). Calling a blocking twin
  on a running event loop raises `RuntimeError`.

## Presigned URLs

`presign_get`, `presign_put` and `astream` are S3-specific methods, so handlers
that use them inject `storage: S3FileStorage` (which `FileStorageModule`
provides alongside `FileStorage`):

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

Both are computed locally and make no request. `expires` is in seconds, defaults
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

## Limits

Static credentials only (no role discovery), no server-side encryption options,
no versioning, and no S3 multipart upload: an upload is bounded by
`max_file_bytes` and held in memory, like the request upload it comes from. The
backend is checked against MinIO in the test suite; it has not been run against
AWS itself. Keep application authorization on your routes: storage does not know
who owns a key.
