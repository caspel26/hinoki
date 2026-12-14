"""S3 storage: SigV4 vector, settings, and the backend against an in-memory S3."""

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Self

import pytest

from hinoki import Hinoki, http
from hinoki.core import ClientConnectError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.http.response import Response
from hinoki.http.stream import Stream
from hinoki.modules import ModuleContext
from hinoki.s3 import S3FileStorage, S3Settings, _target
from hinoki.s3_signing import _Signer, _Target
from hinoki.storage import (
    FileStorage,
    FileStorageModule,
    FileTooLarge,
    InvalidStorageKey,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
    StoredFileNotFound,
)
from hinoki.testing import SyncClient

ACCESS = "AKIATESTSYNTHETIC00"
SECRET = "synthetic-secret-access-key-value"
ENDPOINT = "http://127.0.0.1:9000"


class FixedClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def _xml_error(code: str, message: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Error><Code>{code}</Code><Message>{message}</Message>"
        "<Resource>/photos/test</Resource><RequestId>req-1234567890</RequestId>"
        "<HostId>host-1234567890-abcdef-1234567890</HostId></Error>"
    ).encode()


class FakeS3:
    """Path-style bucket: PUT, GET with Range, HEAD and DELETE of one object."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.status: int | None = None
        self.ignore_range = False
        self.bad_rest_range = False
        self.oversize_rest = False

    async def __call__(
        self,
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        chunks: list[bytes] = []
        while True:
            message = await receive()
            chunk = message.get("body", b"")
            if isinstance(chunk, (bytes, bytearray)):
                chunks.append(bytes(chunk))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        raw_headers = scope["headers"]
        headers: dict[str, str] = {}
        if isinstance(raw_headers, list):
            for pair in raw_headers:
                if isinstance(pair, tuple) and len(pair) == 2:
                    headers[pair[0].decode()] = pair[1].decode()
        method, path = str(scope["method"]), str(scope["path"])
        self.requests.append((method, path, headers))
        status, out, payload = self.answer(method, path, headers, body)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in out.items()],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    def answer(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if self.status is not None:
            return (
                self.status,
                {"content-type": "application/xml"},
                _xml_error("Error", "secret-detail"),
            )
        if not headers.get("authorization", "").startswith(
            f"AWS4-HMAC-SHA256 Credential={ACCESS}/"
        ):
            return (
                403,
                {"content-type": "application/xml"},
                _xml_error("AccessDenied", "Access Denied"),
            )
        key = path.removeprefix("/photos/")
        if method == "PUT":
            meta = {k: v for k, v in headers.items() if k.startswith("x-amz-meta-")}
            meta["content-type"] = headers.get("content-type", "")
            self.objects[key] = (body, meta)
            return 200, {}, b""
        if key not in self.objects:
            return (
                404,
                {"content-type": "application/xml"},
                _xml_error("NoSuchKey", "The specified key does not exist."),
            )
        if method == "DELETE":
            del self.objects[key]
            return 204, {}, b""
        data, meta = self.objects[key]
        out = {"etag": '"' + hashlib.sha256(data).hexdigest()[:16] + '"', **meta}
        if method == "HEAD":
            return 200, out, b""
        return self.read(data, out, headers)

    def read(
        self, data: bytes, out: dict[str, str], headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        spec = headers.get("range")
        if spec is None or self.ignore_range:
            return 200, out, data
        if headers.get("if-match", out["etag"]) != out["etag"]:
            return (
                412,
                {"content-type": "application/xml"},
                _xml_error("PreconditionFailed", "At least one pre-condition failed."),
            )
        start, _, end = spec.removeprefix("bytes=").partition("-")
        first, last = int(start), min(int(end), len(data) - 1)
        if first >= len(data):
            return (
                416,
                {"content-type": "application/xml"},
                _xml_error("InvalidRange", "The requested range is not satisfiable."),
            )
        if first > 0 and self.oversize_rest:
            range_header = f"bytes {first}-{last}/{len(data)}"
            return 206, {**out, "content-range": range_header}, data
        range_start = 0 if (first > 0 and self.bad_rest_range) else first
        out["content-range"] = f"bytes {range_start}-{last}/{len(data)}"
        return 206, out, data[first : last + 1]


def settings(
    *,
    bucket: str = "photos",
    endpoint: str | None = ENDPOINT,
    prefix: str = "",
    session_token: Secret | None = None,
    max_file_bytes: int = 10 * 1024 * 1024,
    chunk_bytes: int = 1024 * 1024,
) -> S3Settings:
    return S3Settings(
        bucket=bucket,
        endpoint=endpoint,
        prefix=prefix,
        access_key_id=Secret(ACCESS),
        secret_access_key=Secret(SECRET),
        session_token=session_token,
        max_file_bytes=max_file_bytes,
        chunk_bytes=chunk_bytes,
    )


def storage_with(
    fake: FakeS3,
    *,
    prefix: str = "",
    session_token: Secret | None = None,
    max_file_bytes: int = 10 * 1024 * 1024,
    chunk_bytes: int = 1024 * 1024,
) -> S3FileStorage:
    client = HTTPClient.fake(app=fake)
    return S3FileStorage(
        settings(
            prefix=prefix,
            session_token=session_token,
            max_file_bytes=max_file_bytes,
            chunk_bytes=chunk_bytes,
        ),
        client=client,
        clock=FixedClock,
    )


def test_presigned_get_matches_the_published_sigv4_vector() -> None:
    signer = _Signer(
        Secret("AKIAIOSFODNN7EXAMPLE"),
        Secret("wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        "us-east-1",
    )
    target = _Target("https", "examplebucket.s3.amazonaws.com", "/")
    url = signer.presign(
        "GET", target, "test.txt", {}, 86400, datetime(2013, 5, 24, tzinfo=UTC)
    )
    assert (
        "X-Amz-Signature="
        "aeeed9bbccd4d02ee5c0109b86d86835f995330da4c265957d157751f604d404"
    ) in url
    assert "X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2F20130524%2Fus-east-1%2Fs3%2F" in url


def test_settings_hide_secrets_and_reject_bad_values(tmp_path: Path) -> None:
    config = settings()
    assert SECRET not in repr(config)
    assert SECRET not in str(config.describe())
    secret_file = tmp_path / "key"
    secret_file.write_text(SECRET)
    loaded = S3Settings.load(
        prefix="S3_",
        env={
            "S3_BUCKET": "photos",
            "S3_ACCESS_KEY_ID": ACCESS,
            "S3_SECRET_ACCESS_KEY_FILE": str(secret_file),
        },
    )
    assert loaded.secret_access_key is not None
    assert loaded.secret_access_key.reveal() == SECRET
    bad_cases: list[Callable[[], S3Settings]] = [
        lambda: settings(bucket="Bad_Name"),
        lambda: settings(endpoint="http://storage.example.com"),
        lambda: settings(endpoint="https://user:pw@storage.example.com"),
        lambda: settings(endpoint="https://@storage.example.com"),
        lambda: settings(endpoint="http://127.0.0.1:0"),
        lambda: settings(endpoint="http://127.0.0.1:99999"),
        lambda: settings(endpoint="http://127.0.0.1:abc"),
        lambda: S3Settings(
            bucket="photos",
            endpoint="https://127.0.0.1:9000",
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            path_style=False,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint="https://[::1]:9000",
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            path_style=False,
        ),
        lambda: settings(prefix="UP/"),
        lambda: settings(session_token=Secret("")),
        lambda: settings(session_token=Secret("tok\nen")),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret("bad key"),
            secret_access_key=Secret(SECRET),
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret("bad\rsecret"),
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=True,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_file_bytes=False,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            timeout=True,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            presign_default_seconds=True,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            presign_default_seconds=9999,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            presign_max_seconds=10**9,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            timeout=1.0,
            connect_timeout=5.0,
        ),
    ]
    for make in bad_cases:
        with pytest.raises(ValueError, match=r".+") as error:
            make()
        assert SECRET not in str(error.value)


def test_targets_and_host_normalization() -> None:
    aws_virtual = _target(
        S3Settings(
            bucket="my-bucket",
            region="eu-west-1",
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        )
    )
    assert aws_virtual == _Target("https", "my-bucket.s3.eu-west-1.amazonaws.com", "/")
    aws_dotted = _target(
        S3Settings(
            bucket="my.bucket",
            region="eu-west-1",
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        )
    )
    assert aws_dotted == _Target("https", "s3.eu-west-1.amazonaws.com", "/my.bucket/")
    lower_http = _target(settings(endpoint="http://127.0.0.1:80"))
    assert lower_http == _Target("http", "127.0.0.1", "/photos/")
    lower_https = _target(settings(endpoint="https://S3.Example.Com:443"))
    assert lower_https == _Target("https", "s3.example.com", "/photos/")
    ipv6 = _target(settings(endpoint="http://[::1]:9000"))
    assert ipv6 == _Target("http", "[::1]:9000", "/photos/")


async def test_roundtrip_stream_and_delete_with_signed_requests() -> None:
    fake = FakeS3()
    storage = storage_with(fake, chunk_bytes=64 * 1024)
    payload = bytes(range(256)) * 600
    saved = await storage.asave(payload, content_type="image/png", filename="é.png")
    assert saved.sha256 == hashlib.sha256(payload).hexdigest()
    assert await storage.aexists(saved.key)
    assert await storage.aread(saved.key) == payload
    pieces = [piece async for piece in storage.astream(saved.key)]
    assert b"".join(pieces) == payload
    assert len(pieces) == 3
    response = await storage.open_response(saved.key)
    assert isinstance(response, Stream)
    assert response.length == len(payload)
    assert "image/png" in str(response.headers)
    assert "%C3%A9.png" in str(response.headers)
    assert await storage.adelete(saved.key)
    assert not await storage.adelete(saved.key)
    assert not await storage.aexists(saved.key)
    for _, _, headers in fake.requests:
        assert "x-amz-content-sha256" in headers
        assert SECRET not in "".join(headers.values())


async def test_limits_and_empty_objects() -> None:
    fake = FakeS3()
    storage = storage_with(fake, max_file_bytes=8)
    with pytest.raises(FileTooLarge):
        await storage.asave(b"123456789")
    saved = await storage.asave(b"12345678")
    with pytest.raises(FileTooLarge):
        await storage.aread(saved.key, max_bytes=4)
    empty = await storage.asave(b"", content_type="image/png", filename="empty.png")
    assert await storage.aread(empty.key) == b""
    assert [p async for p in storage.astream(empty.key)] == []
    empty_resp = await storage.open_response(empty.key, disposition="inline")
    assert isinstance(empty_resp, Stream)
    assert empty_resp.length == 0
    assert "image/png" in str(empty_resp.headers)
    assert "inline" in str(empty_resp.headers)
    assert "empty.png" in str(empty_resp.headers)
    fake.objects[saved.key] = (b"x" * 9, {"content-type": "Image/PNG"})
    with pytest.raises(FileTooLarge):
        await storage.aread(saved.key)
    with pytest.raises(FileTooLarge):
        _ = [p async for p in storage.astream(saved.key, max_bytes=8)]


async def test_xml_errors_under_tiny_limits() -> None:
    fake = FakeS3()
    storage = storage_with(fake, max_file_bytes=8, chunk_bytes=64 * 1024)
    with pytest.raises(StoredFileNotFound):
        await storage.aread("missing/key", max_bytes=4)
    with pytest.raises(StoredFileNotFound):
        _ = [p async for p in storage.astream("missing/key", chunk_bytes=16)]
    fake.status = 403
    with pytest.raises(StorageAccessDenied):
        await storage.aread("missing/key", max_bytes=4)


async def test_stream_rejects_unexpected_ranges_and_midstream_changes() -> None:
    fake = FakeS3()
    storage = storage_with(fake, chunk_bytes=64 * 1024)
    payload = b"a" * (64 * 1024 + 10)
    saved = await storage.asave(payload)

    fake.ignore_range = True
    with pytest.raises(StorageUnavailable):
        _ = [p async for p in storage.astream(saved.key)]
    fake.ignore_range = False

    fake.bad_rest_range = True
    with pytest.raises(StorageUnavailable):
        _ = [p async for p in storage.astream(saved.key)]
    fake.bad_rest_range = False

    fake.oversize_rest = True
    with pytest.raises(StorageUnavailable):
        _ = [p async for p in storage.astream(saved.key)]
    fake.oversize_rest = False

    stream = storage.astream(saved.key)
    first = await anext(stream)
    assert len(first) == 64 * 1024
    fake.objects[saved.key] = (b"b" * len(payload), {})
    with pytest.raises(StorageError):
        await anext(stream)


async def test_prefix_and_session_token_end_to_end() -> None:
    fake = FakeS3()
    token = Secret("synthetic-session-token")
    storage = storage_with(fake, prefix="uploads/v1/", session_token=token)
    saved = await storage.asave(b"hello", content_type="text/plain")
    assert await storage.aexists(saved.key)
    assert await storage.aread(saved.key) == b"hello"
    assert f"/photos/uploads/v1/{saved.key}" in [path for _, path, _ in fake.requests]
    for _, _, headers in fake.requests:
        assert headers.get("x-amz-security-token") == "synthetic-session-token"
    get = storage.presign_get(saved.key, expires=60)
    assert "/photos/uploads/v1/" in get.url
    assert "X-Amz-Security-Token=synthetic-session-token" in get.url
    put = storage.presign_put(content_type="text/plain")
    assert "/photos/uploads/v1/" in put.url
    assert "X-Amz-Security-Token=synthetic-session-token" in put.url
    assert await storage.adelete(saved.key)


async def test_http_client_error_becomes_storage_unavailable() -> None:
    async def fail(
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        raise ClientConnectError("http://127.0.0.1:9000", "connection refused")

    client = HTTPClient.fake(app=fail)
    storage = S3FileStorage(settings(), client=client, clock=FixedClock)
    with pytest.raises(StorageUnavailable):
        await storage.aread("ab/cd")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (404, StoredFileNotFound),
        (403, StorageAccessDenied),
        (503, StorageUnavailable),
        (429, StorageUnavailable),
        (400, StorageError),
    ],
)
async def test_errors_are_typed_and_leak_nothing(
    status: int, error: type[Exception]
) -> None:
    fake = FakeS3()
    storage = storage_with(fake)
    saved = await storage.asave(b"data")
    fake.status = status
    with pytest.raises(error) as raised:
        await storage.aread(saved.key)
    text = f"{raised.value!r} {raised.value}"
    for secret in (saved.key, SECRET, ACCESS, "secret-detail", "127.0.0.1"):
        assert secret not in text


async def test_invalid_keys_and_unstarted_storage() -> None:
    storage = S3FileStorage(settings(), clock=FixedClock)
    with pytest.raises(StorageUnavailable):
        await storage.aread("a/b")
    with pytest.raises(InvalidStorageKey):
        await storage.aread("../etc/passwd")
    with pytest.raises(InvalidStorageKey):
        storage.presign_get("../x")


def test_presigned_urls_expire_and_are_capped() -> None:
    storage = S3FileStorage(settings(), clock=FixedClock)
    get = storage.presign_get("ab/cd", expires=60)
    assert get.url.startswith(f"{ENDPOINT}/photos/ab/cd?X-Amz-Algorithm=")
    assert "X-Amz-Expires=60" in get.url
    assert get.expires_at == datetime(2026, 12, 14, 12, 1, tzinfo=UTC)
    assert get.url not in repr(get)
    put = storage.presign_put(content_type="image/png")
    assert put.method == "PUT"
    assert put.headers == {"content-type": "image/png"}
    assert "content-type" in put.url
    assert "X-Amz-Expires=900" in put.url
    with pytest.raises(InvalidStorageKey):
        storage.presign_put(key="")
    with pytest.raises(ValueError, match="media type"):
        storage.presign_put(content_type="bad type")
    with pytest.raises(ValueError, match="at most 3600"):
        storage.presign_get("ab/cd", expires=3601)
    with pytest.raises(ValueError, match="at least 1"):
        storage.presign_get("ab/cd", expires=0)


async def test_module_starts_and_closes_one_client() -> None:
    storage = S3FileStorage(settings(), clock=FixedClock)
    module = FileStorageModule(storage)
    context = ModuleContext()
    async with module.lifespan(context):
        assert context.get(FileStorage) is storage
        assert storage._client is not None
    assert storage._client is None


async def test_injected_client_is_not_closed_and_sync_fails_on_loop() -> None:
    fake = FakeS3()
    client = HTTPClient.fake(app=fake)
    storage = S3FileStorage(settings(), client=client, clock=FixedClock)
    async with storage:
        assert storage._client is client
    assert storage._client is client
    with pytest.raises(RuntimeError, match="await"):
        storage.save(b"on-loop")


def test_sync_twins_in_standalone_context_manager() -> None:
    with S3FileStorage(settings(), clock=FixedClock) as standalone:
        assert standalone._client is not None
        assert standalone._loop_thread is not None
    assert standalone._client is None
    assert standalone._loop_thread is None

    fake = FakeS3()
    client = HTTPClient.fake(app=fake)
    with S3FileStorage(settings(), client=client, clock=FixedClock) as storage:
        saved = storage.save(b"plain-script", content_type="text/plain")
        assert storage.exists(saved.key)
        assert storage.read(saved.key) == b"plain-script"
        assert storage.delete(saved.key)
        assert not storage.exists(saved.key)
    assert storage._client is client


def test_sync_twins_in_def_handler_and_app_blocking() -> None:
    fake = FakeS3()
    storage = storage_with(fake)

    @http.post("/files")
    def upload(storage_dep: FileStorage) -> dict[str, str]:
        saved = storage_dep.save(b"handler-bytes", content_type="text/plain")
        return {"key": saved.key, "exists": str(storage_dep.exists(saved.key))}

    @http.get("/files")
    def download(key: str, storage_dep: FileStorage) -> Response:
        return Response(body=storage_dep.read(key), content_type="text/plain")

    app = Hinoki(include=[upload, download], modules=[FileStorageModule(storage)])
    with SyncClient(app) as client:
        posted = client.post("/files")
        assert posted.status == 200
        assert isinstance(posted.body, dict)
        key = str(posted.body["key"])
        assert posted.body["exists"] == "True"
        got = client.get("/files", query=f"key={key}")
        assert got.status == 200
        assert got.body == "handler-bytes"

    with app.blocking():
        saved = storage.save(b"blocking-bytes")
        assert storage.exists(saved.key)
        assert storage.read(saved.key) == b"blocking-bytes"
        assert storage.delete(saved.key)
        assert not storage.exists(saved.key)
