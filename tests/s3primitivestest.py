"""Tests for single-DELETE, presigned POST options, and path-prefixed endpoints."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from typing import Self
from urllib.parse import parse_qsl, quote, urlsplit

import pytest

from hinoki import Hinoki, http
from hinoki.core import ClientConnectError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.s3 import S3FileStorage, S3Settings
from hinoki.storage import (
    FileStorageModule,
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


def _sigv4_key(secret: str, date_stamp: str, region: str) -> bytes:
    k_date = hmac.new(
        f"AWS4{secret}".encode(), date_stamp.encode(), hashlib.sha256
    ).digest()
    k_region = hmac.new(k_date, region.encode(), hashlib.sha256).digest()
    k_service = hmac.new(k_region, b"s3", hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def verify_sigv4_headers(
    req: RecordedRequest,
    *,
    secret: str = SECRET,
    region: str = "us-east-1",
    expected_host: str | None = None,
) -> None:
    """Independently verify AWS SigV4 Authorization header using stdlib hmac."""
    lower = dict(req.headers)
    if expected_host is not None and "host" not in lower:
        lower["host"] = expected_host
    auth = lower["authorization"]
    prefix = "AWS4-HMAC-SHA256 "
    assert auth.startswith(prefix)
    parts = dict(item.strip().split("=", 1) for item in auth[len(prefix) :].split(","))
    cred_parts = parts["Credential"].split("/")
    date_stamp = cred_parts[1]
    scope = "/".join(cred_parts[1:])
    assert scope == f"{date_stamp}/{region}/s3/aws4_request"

    signed_names = parts["SignedHeaders"].split(";")
    canonical_headers = "".join(
        f"{name}:{' '.join(lower[name].split())}\n" for name in signed_names
    )
    query_pairs = sorted(
        (quote(k, safe="~"), quote(v, safe="~"))
        for k, v in parse_qsl(req.query, keep_blank_values=True)
    )
    canonical_query = "&".join(f"{k}={v}" for k, v in query_pairs)
    payload_hash = hashlib.sha256(req.body).hexdigest()
    assert lower["x-amz-content-sha256"] == payload_hash
    canonical_request = "\n".join(
        (
            req.method,
            req.path,
            canonical_query,
            canonical_headers,
            parts["SignedHeaders"],
            payload_hash,
        )
    )
    amz_date = lower["x-amz-date"]
    string_to_sign = "\n".join(
        (
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        )
    )
    expected_sig = hmac.new(
        _sigv4_key(secret, date_stamp, region),
        string_to_sign.encode(),
        hashlib.sha256,
    ).hexdigest()
    assert parts["Signature"] == expected_sig


def verify_sigv4_presigned_url(
    url: str,
    *,
    method: str = "GET",
    secret: str = SECRET,
    region: str = "us-east-1",
    headers: Mapping[str, str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Independently verify a SigV4 presigned URL using stdlib hmac."""
    split = urlsplit(url)
    pairs = parse_qsl(split.query, keep_blank_values=True)
    params = dict(pairs)
    sig = params.pop("X-Amz-Signature")
    cred_parts = params["X-Amz-Credential"].split("/")
    date_stamp = cred_parts[1]
    scope = "/".join(cred_parts[1:])
    assert scope == f"{date_stamp}/{region}/s3/aws4_request"

    signed_hdrs: dict[str, str] = {"host": split.netloc}
    if headers:
        for k, v in headers.items():
            signed_hdrs[k.lower()] = v
    signed_names = params["X-Amz-SignedHeaders"].split(";")
    assert signed_names == sorted(signed_hdrs)
    canonical_headers = "".join(
        f"{name}:{' '.join(signed_hdrs[name].split())}\n" for name in signed_names
    )
    canonical_query = "&".join(
        f"{quote(k, safe='~')}={quote(v, safe='~')}"
        for k, v in sorted((k, v) for k, v in pairs if k != "X-Amz-Signature")
    )
    canonical_request = "\n".join(
        (
            method,
            split.path,
            canonical_query,
            canonical_headers,
            params["X-Amz-SignedHeaders"],
            "UNSIGNED-PAYLOAD",
        )
    )
    string_to_sign = "\n".join(
        (
            "AWS4-HMAC-SHA256",
            params["X-Amz-Date"],
            scope,
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        )
    )
    expected_sig = hmac.new(
        _sigv4_key(secret, date_stamp, region),
        string_to_sign.encode(),
        hashlib.sha256,
    ).hexdigest()
    assert sig == expected_sig
    return split.netloc, split.path, params


def verify_sigv4_post_policy(
    fields: Mapping[str, str],
    *,
    secret: str = SECRET,
    region: str = "us-east-1",
    casing: str = "title",
) -> dict[str, object]:
    """Decode and verify a SigV4 presigned POST policy and signature."""
    policy_key = "Policy" if casing == "title" else "policy"
    sig_key = "X-Amz-Signature" if casing == "title" else "x-amz-signature"
    cred_key = "X-Amz-Credential" if casing == "title" else "x-amz-credential"
    date_stamp = fields[cred_key].split("/")[1]
    assert fields[cred_key].endswith(f"/{date_stamp}/{region}/s3/aws4_request")
    policy_b64 = fields[policy_key]
    expected_sig = hmac.new(
        _sigv4_key(secret, date_stamp, region),
        policy_b64.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert fields[sig_key] == expected_sig
    decoded = json.loads(base64.b64decode(policy_b64).decode("utf-8"))
    assert isinstance(decoded, dict)
    return decoded


@dataclass
class RecordedRequest:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes


@dataclass
class RecordingFakeS3:
    """In-memory S3 ASGI fake recording method, path, query, headers and bytes."""

    requests: list[RecordedRequest] = field(default_factory=list)
    objects: dict[str, bytes] = field(default_factory=dict)
    status_by_method: dict[str, int] = field(default_factory=dict)
    scripted: list[tuple[int, bytes] | Exception] = field(default_factory=list)
    delete_returns_404_when_missing: bool = False
    path_prefix: str = "/photos/"

    @staticmethod
    async def _read_body(
        receive: Callable[[], Awaitable[Mapping[str, object]]],
    ) -> bytes:
        chunks: list[bytes] = []
        while True:
            msg = await receive()
            chunk = msg.get("body", b"")
            if isinstance(chunk, (bytes, bytearray)):
                chunks.append(bytes(chunk))
            if not msg.get("more_body"):
                break
        return b"".join(chunks)

    @staticmethod
    def _parse_headers(raw_headers: object) -> dict[str, str]:
        if not isinstance(raw_headers, list):
            return {}
        return {
            pair[0].decode().lower(): pair[1].decode()
            for pair in raw_headers
            if (
                isinstance(pair, tuple)
                and len(pair) == 2
                and isinstance(pair[0], bytes)
                and isinstance(pair[1], bytes)
            )
        }

    async def __call__(
        self,
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        body = await self._read_body(receive)
        headers = self._parse_headers(scope.get("headers"))
        method = str(scope["method"])
        raw_path_obj = scope.get("raw_path")
        path = (
            raw_path_obj.decode()
            if isinstance(raw_path_obj, bytes) and raw_path_obj
            else str(scope["path"])
        )
        raw_qs = scope.get("query_string")
        query = raw_qs.decode() if isinstance(raw_qs, bytes) else ""
        self.requests.append(RecordedRequest(method, path, query, headers, body))

        if self.scripted:
            outcome = self.scripted.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            status, payload = outcome
            await self._reply(
                send, status, payload, {"content-type": "application/xml"}
            )
            return

        status, out, payload = self._dispatch(method, path, body)
        await self._reply(send, status, payload, out)

    def _dispatch(
        self, method: str, path: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if method in self.status_by_method:
            code = self.status_by_method[method]
            return (
                code,
                {"content-type": "application/xml"},
                b"<Error><Code>AccessDenied</Code></Error>",
            )
        if method == "HEAD" and path == self.path_prefix:
            return 200, {}, b""
        key = path.removeprefix(self.path_prefix)
        if method == "PUT":
            self.objects[key] = body
            return 200, {}, b""
        if method == "DELETE":
            if key not in self.objects and self.delete_returns_404_when_missing:
                return (
                    404,
                    {"content-type": "application/xml"},
                    b"<Error><Code>NoSuchKey</Code></Error>",
                )
            self.objects.pop(key, None)
            return 204, {}, b""
        if key not in self.objects:
            return (
                404,
                {"content-type": "application/xml"},
                b"<Error><Code>NoSuchKey</Code></Error>",
            )
        if method == "HEAD":
            return 200, {"content-length": str(len(self.objects[key]))}, b""
        return 200, {"content-length": str(len(self.objects[key]))}, self.objects[key]

    @staticmethod
    async def _reply(
        send: Callable[[Mapping[str, object]], Awaitable[None]],
        status: int,
        payload: bytes,
        headers: Mapping[str, str],
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
            }
        )
        await send({"type": "http.response.body", "body": payload})


def _make_storage(
    fake: RecordingFakeS3,
    *,
    endpoint: str | None = ENDPOINT,
    path_style: bool | None = None,
    retries: int = 2,
    region: str = "us-east-1",
    allow_insecure: bool = False,
) -> S3FileStorage:
    return S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=endpoint,
            region=region,
            path_style=path_style,
            allow_insecure=allow_insecure,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=retries,
            retry_base_delay=0.001,
            retry_max_delay=0.005,
        ),
        client=HTTPClient.fake(app=fake),
        clock=FixedClock,
    )


# ---- Change 1: Single-request DELETE (adelete_object / delete_object) ----


async def test_delete_object_succeeds_with_delete_only_credentials() -> None:
    fake = RecordingFakeS3()
    fake.objects["docs/a.pdf"] = b"pdf-bytes"
    fake.status_by_method["HEAD"] = 403
    storage = _make_storage(fake)

    # Port contract adelete() still runs HEAD first and fails with 403.
    with pytest.raises(StorageAccessDenied):
        await storage.adelete("docs/a.pdf")
    assert [r.method for r in fake.requests] == ["HEAD"]
    assert "docs/a.pdf" in fake.objects

    fake.requests.clear()
    await storage.adelete_object("docs/a.pdf")
    assert [r.method for r in fake.requests] == ["DELETE"]
    assert "docs/a.pdf" not in fake.objects
    req = fake.requests[0]
    verify_sigv4_headers(req, expected_host="127.0.0.1:9000")


async def test_delete_object_missing_key_204_returns_none_with_one_request() -> None:
    fake = RecordingFakeS3()
    storage = _make_storage(fake)

    await storage.adelete_object("missing/file.bin")
    assert len(fake.requests) == 1
    assert fake.requests[0].method == "DELETE"


@pytest.mark.parametrize(
    ("status", "exc_type"),
    [
        (404, StoredFileNotFound),
        (403, StorageAccessDenied),
        (401, StorageAccessDenied),
        (400, StorageError),
    ],
)
async def test_delete_object_refusals_are_not_retried(
    status: int, exc_type: type[Exception]
) -> None:
    fake = RecordingFakeS3()
    fake.status_by_method["DELETE"] = status
    storage = _make_storage(fake, retries=3)

    with pytest.raises(exc_type):
        await storage.adelete_object("docs/a.pdf")
    assert len(fake.requests) == 1


async def test_delete_object_retries_transient_errors_and_transport_failures() -> None:
    fake = RecordingFakeS3()
    fake.objects["docs/b.pdf"] = b"data"
    fake.scripted = [
        ClientConnectError("http://127.0.0.1:9000", "reset"),
        (503, b"<Error><Code>ServiceUnavailable</Code></Error>"),
    ]
    storage = _make_storage(fake, retries=3)

    await storage.adelete_object("docs/b.pdf")
    assert [r.method for r in fake.requests] == ["DELETE", "DELETE", "DELETE"]
    assert "docs/b.pdf" not in fake.objects

    fake.requests.clear()
    fake.scripted = [
        (429, b"<Error><Code>SlowDown</Code></Error>"),
        TimeoutError("timed out"),
        (500, b"<Error><Code>InternalError</Code></Error>"),
    ]
    with pytest.raises(StorageUnavailable):
        await storage.adelete_object("docs/b.pdf")
    assert len(fake.requests) == 3


async def test_delete_object_validates_key_and_started_state() -> None:
    fake = RecordingFakeS3()
    unstarted = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    with pytest.raises(StorageUnavailable):
        await unstarted.adelete_object("a/b.txt")

    storage = _make_storage(fake)
    with pytest.raises(InvalidStorageKey):
        await storage.adelete_object("../secret")
    assert fake.requests == []


def test_sync_delete_object_standalone_and_handler() -> None:
    fake = RecordingFakeS3()
    fake.objects["sync/1.txt"] = b"one"
    fake.objects["sync/2.txt"] = b"two"
    fake.status_by_method["HEAD"] = 403
    client = HTTPClient.fake(app=fake)

    with S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        client=client,
        clock=FixedClock,
    ) as storage:
        storage.delete_object("sync/1.txt")
        assert "sync/1.txt" not in fake.objects
        assert [r.method for r in fake.requests] == ["DELETE"]

        @http.delete("/objects/{name}")
        def remove(name: str, dep: S3FileStorage) -> None:
            dep.delete_object(f"sync/{name}")

        app = Hinoki(include=[remove], modules=[FileStorageModule(storage)])
        with SyncClient(app) as web:
            res = web.delete("/objects/2.txt")
            assert res.status == 204
        assert "sync/2.txt" not in fake.objects


# ---- Change 2: Presigned POST field_casing & content_type_mode ----


def test_presign_post_default_title_casing_and_media_type() -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            session_token=Secret("tok-1"),
        ),
        clock=FixedClock,
    )
    post = storage.presign_post(
        "uploads/doc.pdf",
        content_type="Application/PDF",
        min_content_length=1,
        max_content_length=1024,
        expires=300,
    )
    assert set(post.fields) == {
        "key",
        "X-Amz-Algorithm",
        "X-Amz-Credential",
        "X-Amz-Date",
        "X-Amz-Security-Token",
        "Content-Type",
        "Policy",
        "X-Amz-Signature",
    }
    assert post.fields["Content-Type"] == "application/pdf"
    policy = verify_sigv4_post_policy(post.fields, casing="title")
    assert policy["expiration"] == "2026-12-14T12:05:00Z"
    conditions = policy["conditions"]
    assert isinstance(conditions, list)
    assert {"bucket": "photos"} in conditions
    assert {"key": "uploads/doc.pdf"} in conditions
    assert {"Content-Type": "application/pdf"} in conditions
    assert ["content-length-range", 1, 1024] in conditions
    assert {"x-amz-security-token": "tok-1"} in conditions


async def test_presign_post_lower_casing_and_optional_mime() -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            session_token=Secret("tok-2"),
        ),
        clock=FixedClock,
    )
    post = await storage.apresign_post(
        "uploads/no-mime.bin",
        min_content_length=1,
        max_content_length=2048,
        expires=600,
        field_casing="lower",
    )
    assert set(post.fields) == {
        "key",
        "x-amz-algorithm",
        "x-amz-credential",
        "x-amz-date",
        "x-amz-security-token",
        "policy",
        "x-amz-signature",
    }
    assert "Content-Type" not in post.fields
    policy = verify_sigv4_post_policy(post.fields, casing="lower")
    assert policy["expiration"] == "2026-12-14T12:10:00Z"
    conditions = policy["conditions"]
    assert isinstance(conditions, list)
    assert {"bucket": "photos"} in conditions
    assert {"key": "uploads/no-mime.bin"} in conditions
    assert ["content-length-range", 1, 2048] in conditions
    assert not any(
        isinstance(item, dict) and "Content-Type" in item for item in conditions
    )


@pytest.mark.parametrize(
    "raw_ct",
    ["Image/PNG", "text/plain; charset=utf-8", "pdf"],
)
def test_presign_post_header_content_type_mode_preserves_value(raw_ct: str) -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    post = storage.presign_post(
        "uploads/item",
        content_type=raw_ct,
        min_content_length=1,
        max_content_length=512,
        field_casing="lower",
        content_type_mode="header",
    )
    assert post.fields["Content-Type"] == raw_ct
    policy = verify_sigv4_post_policy(post.fields, casing="lower")
    conditions = policy["conditions"]
    assert isinstance(conditions, list)
    assert {"Content-Type": raw_ct} in conditions


@pytest.mark.parametrize(
    "bad_ct",
    [
        "",
        "   ",
        " text/plain ",
        "a" * 256,
        "text/plain\r\nx-injected: 1",
        "text/plain\x00",
        "application/pdf; name=café",
    ],
)
def test_presign_post_header_mode_rejects_unsafe_values(bad_ct: str) -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    with pytest.raises(ValueError, match=r"content_type|header value"):
        storage.presign_post(
            "uploads/item",
            content_type=bad_ct,
            content_type_mode="header",
        )


def test_presign_post_rejects_invalid_mode_options() -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    with pytest.raises(ValueError, match="field_casing"):
        storage.presign_post("k", field_casing="upper")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="content_type_mode"):
        storage.presign_post("k", content_type_mode="raw")  # type: ignore[arg-type]


# ---- Change 3: Path-prefixed S3 endpoints ----


@pytest.mark.parametrize(
    ("endpoint", "path_style", "expected_host", "expected_prefix"),
    [
        (
            "https://gateway.example.test/s3",
            None,
            "gateway.example.test",
            "/s3/photos/",
        ),
        (
            "https://gateway.example.test/s3/",
            True,
            "gateway.example.test",
            "/s3/photos/",
        ),
        (
            "https://gateway.example.test/api/v1/s3",
            True,
            "gateway.example.test",
            "/api/v1/s3/photos/",
        ),
        (
            "https://gateway.example.test/s3",
            False,
            "photos.gateway.example.test",
            "/s3/",
        ),
        (
            "http://127.0.0.1:9000/s3",
            None,
            "127.0.0.1:9000",
            "/s3/photos/",
        ),
    ],
)
async def test_path_prefixed_endpoint_bucket_object_and_presign(
    endpoint: str,
    path_style: bool | None,
    expected_host: str,
    expected_prefix: str,
) -> None:
    fake = RecordingFakeS3(path_prefix=expected_prefix)
    storage = _make_storage(fake, endpoint=endpoint, path_style=path_style)

    assert await storage.ahead_bucket()
    await storage.aput_object("dir/file.txt", b"hello", content_type="text/plain")
    assert await storage.aread("dir/file.txt") == b"hello"
    meta = await storage.ahead_object("dir/file.txt")
    assert meta.size == 5
    await storage.adelete_object("dir/file.txt")

    expected_paths = [
        expected_prefix,
        f"{expected_prefix}dir/file.txt",
        f"{expected_prefix}dir/file.txt",
        f"{expected_prefix}dir/file.txt",
        f"{expected_prefix}dir/file.txt",
    ]
    assert [r.path for r in fake.requests] == expected_paths
    for req in fake.requests:
        verify_sigv4_headers(req, expected_host=expected_host)

    get_url = storage.presign_get("dir/file.txt", expires=60).url
    host, path, _ = verify_sigv4_presigned_url(get_url, method="GET")
    assert host == expected_host
    assert path == f"{expected_prefix}dir/file.txt"

    put_presign = storage.presign_put(
        "dir/file.txt", content_type="text/plain", expires=60
    )
    host, path, _ = verify_sigv4_presigned_url(
        put_presign.url, method="PUT", headers=put_presign.headers
    )
    assert host == expected_host
    assert path == f"{expected_prefix}dir/file.txt"

    post = storage.presign_post("dir/file.txt", expires=60)
    assert (
        post.url
        == f"{endpoint.split('://', maxsplit=1)[0]}://{expected_host}{expected_prefix}"
    )
    verify_sigv4_post_policy(post.fields)


async def test_path_prefixed_endpoint_service_and_list_ops() -> None:
    fake = RecordingFakeS3(path_prefix="/s3/photos/")
    storage = _make_storage(fake, endpoint="https://gateway.example.test/s3")

    # list_objects_page sends GET /s3/photos/?list-type=2&max-keys=1000
    fake.scripted = [
        (
            200,
            b"<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>",
        ),
        (
            200,
            b"<ListAllMyBucketsResult><Buckets><Bucket><Name>photos</Name>"
            b"</Bucket></Buckets></ListAllMyBucketsResult>",
        ),
    ]
    page = await storage.alist_objects_page()
    assert page.contents == ()
    buckets = await storage.alist_buckets()
    assert [b.name for b in buckets] == ["photos"]

    list_req, svc_req = fake.requests
    assert list_req.path == "/s3/photos/"
    assert svc_req.path == "/s3/"
    verify_sigv4_headers(list_req, expected_host="gateway.example.test")
    verify_sigv4_headers(svc_req, expected_host="gateway.example.test")


@pytest.mark.parametrize(
    ("endpoint", "path_style", "expected_host", "expected_prefix"),
    [
        (
            "https://gateway.example.test/s3",
            True,
            "gateway.example.test",
            "/s3/photos/",
        ),
        (
            "https://gateway.example.test/s3",
            False,
            "photos.gateway.example.test",
            "/s3/",
        ),
    ],
)
async def test_path_prefixed_endpoint_special_keys_and_unicode(
    endpoint: str,
    path_style: bool,
    expected_host: str,
    expected_prefix: str,
) -> None:
    special_key = "dir/a b+c%20d%25e~1/café 日本語.pdf"
    encoded_key = (
        "dir/a%20b%2Bc%2520d%2525e~1/caf%C3%A9%20%E6%97%A5%E6%9C%AC%E8%AA%9E.pdf"
    )
    fake = RecordingFakeS3(path_prefix=expected_prefix)
    storage = _make_storage(fake, endpoint=endpoint, path_style=path_style)

    await storage.aput_object(
        special_key, b"unicode-bytes", content_type="application/pdf"
    )
    assert await storage.aread(special_key) == b"unicode-bytes"
    await storage.adelete_object(special_key)

    for req in fake.requests:
        assert req.path == f"{expected_prefix}{encoded_key}"
        verify_sigv4_headers(req, expected_host=expected_host)

    get_url = storage.presign_get(special_key, expires=60).url
    host, path, _ = verify_sigv4_presigned_url(get_url, method="GET")
    assert host == expected_host
    assert path == f"{expected_prefix}{encoded_key}"


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "https://gateway.example.test//s3",
        "https://gateway.example.test/s3//v1",
        "https://gateway.example.test/s3//",
        "https://gateway.example.test/./s3",
        "https://gateway.example.test/s3/..",
        "https://gateway.example.test/s3%2Fsub",
        "https://gateway.example.test/my s3",
        "https://gateway.example.test/s3\\a",
        "https://gateway.example.test/s3/café",
        "https://gateway.example.test/s3?q=1",
        "https://gateway.example.test/s3#frag",
        "http://gateway.example.test/s3",
    ],
)
def test_rejected_path_prefixed_endpoints(bad_endpoint: str) -> None:
    with pytest.raises(ValueError, match=r".+"):
        S3Settings(
            bucket="photos",
            endpoint=bad_endpoint,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        )


def test_rejected_ip_virtual_and_sts_path_endpoints() -> None:
    with pytest.raises(ValueError, match="IP endpoint"):
        S3Settings(
            bucket="photos",
            endpoint="https://127.0.0.1:9000/s3",
            path_style=False,
        )
    with pytest.raises(ValueError, match="must not have a path"):
        S3Settings(
            bucket="photos",
            sts_endpoint="https://sts.example.test/v1",
        )
