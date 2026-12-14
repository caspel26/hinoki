"""Regression tests for S3 review findings."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, tzinfo
from io import BytesIO
from pathlib import Path
from typing import Self

import pytest

from hinoki.core import ClientResponseTooLargeError
from hinoki.fields import Secret
from hinoki.http.clients import ClientResponse, HTTPClient
from hinoki.s3 import (
    CompletedPart,
    ContainerCredentialProvider,
    DefaultCredentialChain,
    IMDSv2CredentialProvider,
    ProfileCredentialProvider,
    S3FileStorage,
    S3Settings,
)
from hinoki.s3_credentials import _env_secret, _read_secret_file, _sts_target
from hinoki.s3_helpers import _check_xml_error_body
from hinoki.s3_retry import RetryPolicy, run_with_retry
from hinoki.s3_types import _validate_token_secret
from hinoki.storage import (
    FileTooLarge,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
    StoredFileNotFound,
)

ACCESS = "AKIATESTSYNTHETIC00"
SECRET = "synthetic-secret-access-key-value"
ENDPOINT = "http://127.0.0.1:9000"


class FixedClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


def _fake_client(
    handler: Callable[
        [str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]
    ],
) -> HTTPClient:
    async def app(
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        chunks: list[bytes] = []
        while True:
            msg = await receive()
            chunk = msg.get("body", b"")
            if isinstance(chunk, (bytes, bytearray)):
                chunks.append(bytes(chunk))
            if not msg.get("more_body"):
                break
        headers: dict[str, str] = {}
        raw_headers = scope.get("headers")
        if isinstance(raw_headers, list):
            for pair in raw_headers:
                if (
                    isinstance(pair, tuple)
                    and len(pair) == 2
                    and isinstance(pair[0], bytes)
                    and isinstance(pair[1], bytes)
                ):
                    headers[pair[0].decode().lower()] = pair[1].decode()
        raw_qs = scope.get("query_string")
        path = str(scope["path"])
        if isinstance(raw_qs, bytes) and raw_qs:
            path = f"{path}?{raw_qs.decode()}"
        status, out, payload = handler(
            str(scope["method"]), path, headers, b"".join(chunks)
        )
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in out.items()],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    return HTTPClient.fake(app=app)


def _storage(
    handler: Callable[
        [str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]
    ],
    *,
    prefix: str = "",
    retries: int = 2,
    concurrency: int = 2,
) -> S3FileStorage:
    return S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            prefix=prefix,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=retries,
            retry_base_delay=0.001,
            retry_max_delay=0.01,
            multipart_concurrency=concurrency,
        ),
        client=_fake_client(handler),
        clock=FixedClock,
    )


async def test_bucket_and_source_bucket_validation() -> None:
    storage = _storage(lambda *_: (200, {}, b""))
    for bad in ("../evil", "Bad_Bucket", "evil.com/path", "ab"):
        with pytest.raises(ValueError, match="bucket"):
            await storage.ahead_bucket(bad)
        with pytest.raises(ValueError, match="bucket"):
            await storage.acreate_bucket(bad)
        with pytest.raises(ValueError, match="bucket"):
            await storage.adelete_bucket(bad)
        with pytest.raises(ValueError, match="bucket"):
            await storage.aget_bucket_versioning(bad)
        with pytest.raises(ValueError, match="bucket"):
            await storage.acopy_object("a", "b", source_bucket=bad)


async def test_http_200_xml_error_in_copy_and_complete_multipart() -> None:
    calls = 0

    def copy_handler(*_: object) -> tuple[int, dict[str, str], bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 200, {}, b"<Error><Code>SlowDown</Code></Error>"
        return (
            200,
            {},
            b'<CopyObjectResult><ETag>"ok"</ETag></CopyObjectResult>',
        )

    storage = _storage(copy_handler, retries=2)
    copied = await storage.acopy_object("a", "b")
    assert copied.etag == '"ok"'
    assert calls == 2

    denied_storage = _storage(
        lambda *_: (200, {}, b"<Error><Code>AccessDenied</Code></Error>")
    )
    with pytest.raises(StorageAccessDenied):
        await denied_storage.acopy_object("a", "b")
    with pytest.raises(StorageAccessDenied):
        await denied_storage.acomplete_multipart_upload(
            "a", "u1", [CompletedPart(1, '"e"')]
        )

    empty_etag_storage = _storage(lambda *_: (200, {}, b"<CopyObjectResult/>"))
    with pytest.raises(StorageError):
        await empty_etag_storage.acopy_object("a", "b")


async def test_header_injection_metadata_roundtrip_and_tagging_limits() -> None:
    def head_handler(
        *_: object,
    ) -> tuple[int, dict[str, str], bytes]:
        return (
            200,
            {
                "content-length": "1",
                "content-type": "text/plain",
                "x-amz-meta-ratio": "50%25",
                "x-amz-meta-filename": "a%20b.txt",
            },
            b"",
        )

    storage = _storage(head_handler)
    meta = await storage.ahead_object("a")
    assert meta.metadata["ratio"] == "50%25"

    with pytest.raises(ValueError, match="header"):
        await storage.aput_object("a", b"x", cache_control="max-age=1\r\nEvil: 1")
    with pytest.raises(ValueError, match="metadata"):
        await storage.aput_object("a", b"x", metadata={"bad key": "v"})
    with pytest.raises(ValueError, match="header"):
        await storage.aput_object("a", b"x", metadata={"k": "v\nEvil: 1"})
    with pytest.raises(ValueError, match="media type"):
        storage.presign_get("a", response_content_type="bad type")
    with pytest.raises(ValueError, match="header"):
        storage.presign_get("a", response_content_disposition="inline\r\nX: 1")
    with pytest.raises(ValueError, match="metadata"):
        storage.presign_post("a", metadata={"bad key": "v"})
    with pytest.raises(ValueError, match="header"):
        storage.presign_post("a", acl="private\r\n")
    with pytest.raises(ValueError, match="media type"):
        storage.presign_post("a", content_type="")

    post = storage.presign_post(
        "a",
        content_type="image/png",
        min_content_length=1,
        max_content_length=1024,
    )
    policy = json.loads(base64.b64decode(post.fields["Policy"]).decode())
    assert ["content-length-range", 1, 1024] in policy["conditions"]

    too_many = {f"k{i}": "v" for i in range(11)}
    with pytest.raises(ValueError, match="tags"):
        await storage.aput_object("a", b"x", tags=too_many)
    with pytest.raises(ValueError, match="tag"):
        await storage.aput_object_tagging("a", {"": "v"})
    with pytest.raises(ValueError, match="tag"):
        await storage.aput_object_tagging("a", {"k" * 129: "v"})
    with pytest.raises(ValueError, match="tag"):
        await storage.aput_object_tagging("a", {"k": "v" * 257})


async def test_versions_pagination_with_prefix_and_repeated_token() -> None:
    seen_queries: list[str] = []

    def ver_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        seen_queries.append(path)
        if "key-marker=uploads%2Fk1" in path:
            return (
                200,
                {},
                b"<ListVersionsResult><IsTruncated>false</IsTruncated>"
                b'<Version><Key>uploads/k2</Key><VersionId>v2</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version>'
                b"</ListVersionsResult>",
            )
        return (
            200,
            {},
            b"<ListVersionsResult><IsTruncated>true</IsTruncated>"
            b"<NextKeyMarker>uploads/k1</NextKeyMarker><NextVersionIdMarker>v1</NextVersionIdMarker>"
            b'<Version><Key>uploads/k1</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version>'
            b"</ListVersionsResult>",
        )

    storage = _storage(ver_handler, prefix="uploads/")
    versions = [v async for v in storage.alist_object_versions()]
    assert [v.key for v in versions] == ["k1", "k2"]
    assert "uploads%2Fuploads" not in seen_queries[1]

    loop_storage = _storage(
        lambda *_: (
            200,
            {},
            b"<ListBucketResult><IsTruncated>true</IsTruncated>"
            b"<NextContinuationToken>same</NextContinuationToken></ListBucketResult>",
        )
    )
    with pytest.raises(StorageUnavailable):
        _ = [o async for o in loop_storage.alist_objects()]


async def test_credential_fixes_and_apresign_and_profile_percent(
    tmp_path: Path,
) -> None:
    assert _sts_target("us-east-1", "http://[::1]:8080").host == "[::1]:8080"

    with pytest.raises(ValueError, match="endpoint"):
        S3Settings(bucket="photos", imds_endpoint="http://evil.example.com")

    creds_f = tmp_path / "creds"
    creds_f.write_text(
        "[default]\naws_access_key_id=AKIA123\naws_secret_access_key=sec%ret%val\n"
    )
    prof = ProfileCredentialProvider(
        credentials_file=creds_f, config_file=tmp_path / "none"
    )
    resolved = await prof.aresolve()
    assert resolved.secret_access_key.reveal() == "sec%ret%val"

    # EKS Pod Identity link-local URI + Bearer token with space
    seen_auth: list[str] = []

    def eks_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        seen_auth.append(headers.get("authorization", ""))
        return (
            200,
            {},
            json.dumps(
                {
                    "AccessKeyId": "AKIAEKS0000000000000",
                    "SecretAccessKey": "eks-sec",
                    "Token": "eks-tok",
                    "Expiration": "2099-01-01T00:00:00Z",
                }
            ).encode(),
        )

    ecs = ContainerCredentialProvider(
        env={
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN": "Bearer my-jwt-token",
        }
    )
    eks_creds = await ecs.aresolve(_fake_client(eks_handler))
    assert eks_creds.access_key_id.reveal() == "AKIAEKS0000000000000"
    assert seen_auth == ["Bearer my-jwt-token"]

    # apresign_get works with network provider before any S3 call
    chain = DefaultCredentialChain(
        env={
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        use_imds=False,
    )
    net_storage = S3FileStorage(
        S3Settings(bucket="photos", endpoint=ENDPOINT),
        client=_fake_client(eks_handler),
        credential_provider=chain,
        clock=FixedClock,
    )
    url = await net_storage.apresign_get("k", expires=60)
    assert "X-Amz-Signature=" in url.url

    # IMDS role URL-encoding
    seen_paths: list[str] = []

    def imds_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        seen_paths.append(path)
        if method == "PUT":
            return 200, {}, b"tok"
        if path.endswith("/"):
            return 200, {}, b"role/with space"
        return (
            200,
            {},
            json.dumps(
                {
                    "AccessKeyId": "AKIAIMDS000000000000",
                    "SecretAccessKey": "imds-sec",
                }
            ).encode(),
        )

    imds = IMDSv2CredentialProvider(env={})
    await imds.aresolve(_fake_client(imds_handler))
    assert seen_paths[-1].endswith("role%2Fwith%20space")


class _ConcurrencyFakeApp:
    def __init__(self) -> None:
        self.in_flight = 0
        self.max_in_flight = 0
        self.seen_create_bodies: list[bytes] = []
        self.delete_calls = 0

    async def __call__(
        self,
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        body = await self._read_body(receive)
        raw_qs = scope.get("query_string")
        qs = raw_qs.decode() if isinstance(raw_qs, bytes) else ""
        status, headers, resp = await self._dispatch(str(scope["method"]), qs, body)
        await send(
            {"type": "http.response.start", "status": status, "headers": headers}
        )
        await send({"type": "http.response.body", "body": resp})

    async def _read_body(
        self, receive: Callable[[], Awaitable[Mapping[str, object]]]
    ) -> bytes:
        chunks: list[bytes] = []
        while True:
            msg = await receive()
            chunk = msg.get("body", b"")
            if isinstance(chunk, (bytes, bytearray)):
                chunks.append(bytes(chunk))
            if not msg.get("more_body"):
                return b"".join(chunks)

    async def _dispatch(
        self, method: str, qs: str, body: bytes
    ) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
        if "uploads" in qs:
            return (
                200,
                [],
                b"<InitiateMultipartUploadResult><UploadId>u1</UploadId></InitiateMultipartUploadResult>",
            )
        if method == "PUT" and "partNumber=" in qs:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            await asyncio.sleep(0.02)
            self.in_flight -= 1
            return 200, [(b"etag", b'"e"')], b""
        if method == "POST" and "uploadId=" in qs:
            return (
                200,
                [],
                b'<CompleteMultipartUploadResult><ETag>"c"</ETag></CompleteMultipartUploadResult>',
            )
        if method == "POST" and "delete" in qs:
            self.delete_calls += 1
            return 503, [], b"<Error><Code>SlowDown</Code></Error>"
        self.seen_create_bodies.append(body)
        return 200, [], b""


async def test_multipart_concurrency_create_bucket_region_and_delete_idempotency() -> (
    None
):
    app = _ConcurrencyFakeApp()
    part_size = 5 * 1024 * 1024
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            region="eu-west-1",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=part_size,
            multipart_concurrency=2,
            retries=2,
            retry_base_delay=0.001,
            retry_max_delay=0.01,
        ),
        client=HTTPClient.fake(app=app),
        clock=FixedClock,
    )

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"a" * part_size

    saved = await storage.asave_stream(chunks())
    assert saved.size == 3 * part_size
    assert app.max_in_flight == 2

    # acreate_bucket uses settings.region when region is omitted
    await storage.acreate_bucket("new-bucket")
    assert (
        b"<LocationConstraint>eu-west-1</LocationConstraint>"
        in app.seen_create_bodies[0]
    )

    # unversioned adelete_objects is NOT retried
    with pytest.raises(StorageUnavailable):
        await storage.adelete_objects(["a"])
    assert app.delete_calls == 1

    # asave above multipart_threshold_bytes works when max_multipart_bytes allows it
    assert await storage.asave_stream(BytesIO(b"hello")) is not None
    with pytest.raises(FileTooLarge):
        await storage.asave(b"x" * 10, max_bytes=5)

    # asave above threshold + max_multipart_bytes -> FileTooLarge
    small_mp = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=part_size,
            multipart_threshold_bytes=100,
            max_multipart_bytes=part_size + 10,
        ),
        client=HTTPClient.fake(app=app),
        clock=FixedClock,
    )
    with pytest.raises(FileTooLarge):
        await small_mp.asave(b"x" * (part_size + 20), max_bytes=part_size + 20)

    # acreate_multipart_upload with checksum_sha256=False
    mp_no_cs = await storage.acreate_multipart_upload("mp-no-cs", checksum_sha256=False)
    assert mp_no_cs.upload_id == "u1"


async def test_additional_coverage_for_review_fixes(tmp_path: Path) -> None:
    # _validate_token_secret & _validate_imds_endpoint
    with pytest.raises(ValueError, match="empty"):
        _validate_token_secret(Secret(""), "tok")
    with pytest.raises(ValueError, match="invalid"):
        _validate_token_secret(Secret("bad\ntok"), "tok")
    with pytest.raises(ValueError, match="imds_endpoint"):
        S3Settings(bucket="photos", imds_endpoint="ftp://127.0.0.1")
    with pytest.raises(ValueError, match="imds_endpoint"):
        S3Settings(bucket="photos", imds_endpoint="http://127.0.0.1/path")

    # _check_xml_error_body all branches
    _check_xml_error_body(b"<Error><Message>no-code</Message></Error>")
    with pytest.raises(StoredFileNotFound):
        _check_xml_error_body(b"<Error><Code>NoSuchKey</Code></Error>")
    with pytest.raises(StorageUnavailable):
        _check_xml_error_body(b"<Error><Code>InternalError</Code></Error>")
    with pytest.raises(StorageError):
        _check_xml_error_body(b"<Error><Code>MalformedXML</Code></Error>")

    # Credential error wrapping
    bad_utf8 = tmp_path / "bad_utf8"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(StorageAccessDenied):
        _read_secret_file(str(bad_utf8))
    with pytest.raises(StorageAccessDenied):
        _env_secret({"AWS_ACCESS_KEY_ID": "bad\nkey"}, "AWS_ACCESS_KEY_ID")
    prof_bad = ProfileCredentialProvider(
        credentials_file=bad_utf8, config_file=tmp_path / "none"
    )
    with pytest.raises(StorageAccessDenied):
        await prof_bad.aresolve()

    # Retry deadline exceeded after attempt 0 & too_large_is_unavailable
    async def slow_fail() -> ClientResponse:
        await asyncio.sleep(0.02)
        return ClientResponse(503, {}, b"", "http://127.0.0.1")

    with pytest.raises(StorageUnavailable):
        await run_with_retry(
            RetryPolicy(
                max_attempts=3, base_delay=0.001, max_delay=0.002, total_deadline=0.01
            ),
            "GET",
            slow_fail,
        )

    async def too_large() -> ClientResponse:
        raise ClientResponseTooLargeError(100, 10)

    with pytest.raises(StorageUnavailable):
        await run_with_retry(
            RetryPolicy(), "GET", too_large, too_large_is_unavailable=True
        )

    # apresign_* & sync fallback with network provider
    def eks_handler(*_: object) -> tuple[int, dict[str, str], bytes]:
        return (
            200,
            {},
            json.dumps(
                {
                    "AccessKeyId": "AKIAEKS0000000000000",
                    "SecretAccessKey": "eks-sec",
                    "Expiration": "2099-01-01T00:00:00Z",
                }
            ).encode(),
        )

    chain = DefaultCredentialChain(
        env={
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        use_imds=False,
    )
    net_storage = S3FileStorage(
        S3Settings(bucket="photos", endpoint=ENDPOINT),
        client=_fake_client(eks_handler),
        credential_provider=chain,
        clock=FixedClock,
    )
    assert (await net_storage.apresign_put("k")).method == "PUT"
    assert (await net_storage.apresign_head("k", version_id="v1")).method == "HEAD"
    assert (await net_storage.apresign_delete("k", version_id="v1")).method == "DELETE"
    assert (await net_storage.apresign_post("k")).fields["key"] == "k"

    # Sync presign fallback when cached credentials are not yet resolved
    chain2 = DefaultCredentialChain(
        env={
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        use_imds=False,
    )
    net2 = S3FileStorage(
        S3Settings(bucket="photos", endpoint=ENDPOINT),
        client=_fake_client(eks_handler),
        credential_provider=chain2,
        clock=FixedClock,
    )
    url_sync = await asyncio.to_thread(net2.presign_get, "k")
    assert "X-Amz-Signature=" in url_sync.url
    chain3 = DefaultCredentialChain(
        env={
            "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        use_imds=False,
    )
    net3 = S3FileStorage(
        S3Settings(bucket="photos", endpoint=ENDPOINT),
        client=_fake_client(eks_handler),
        credential_provider=chain3,
        clock=FixedClock,
    )
    post_sync = await asyncio.to_thread(net3.presign_post, "k")
    assert post_sync.fields["key"] == "k"

    # Sync list_objects & list_object_versions repeated token -> StorageUnavailable
    loop_obj = _storage(
        lambda *_: (
            200,
            {},
            b"<ListBucketResult><IsTruncated>true</IsTruncated>"
            b"<NextContinuationToken>same</NextContinuationToken></ListBucketResult>",
        )
    )
    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(lambda: list(loop_obj.list_objects()))

    loop_ver = _storage(
        lambda *_: (
            200,
            {},
            b"<ListVersionsResult><IsTruncated>true</IsTruncated>"
            b"<NextKeyMarker>k1</NextKeyMarker></ListVersionsResult>",
        )
    )
    with pytest.raises(StorageUnavailable):
        _ = [v async for v in loop_ver.alist_object_versions()]
    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(lambda: list(loop_ver.list_object_versions()))

    # save_stream threaded early failure & exception
    fail_mp = _storage(lambda *_: (500, {}, b""))

    def failing_iter() -> list[bytes]:
        return [b"x" * (5 * 1024 * 1024), b"y" * (5 * 1024 * 1024)]

    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(lambda: fail_mp.save_stream(iter(failing_iter())))


async def test_remaining_100_coverage_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    # Verify FileTooLarge propagation and deadline exhaustion in retry loop.
    async def too_large() -> ClientResponse:
        raise ClientResponseTooLargeError(100, 10)

    with pytest.raises(FileTooLarge):
        await run_with_retry(
            RetryPolicy(), "GET", too_large, too_large_is_unavailable=False
        )

    async def slow_503() -> ClientResponse:
        await asyncio.sleep(0.01)
        return ClientResponse(503, {}, b"", "http://127.0.0.1")

    with pytest.raises(StorageUnavailable):
        await run_with_retry(
            RetryPolicy(
                max_attempts=2, base_delay=0.001, max_delay=0.001, total_deadline=0.005
            ),
            "GET",
            slow_503,
        )

    # acomplete_multipart_upload missing ETag -> StorageError
    no_etag_st = _storage(lambda *_: (200, {}, b"<CompleteMultipartUploadResult/>"))
    with pytest.raises(StorageError):
        await no_etag_st.acomplete_multipart_upload(
            "a", "u1", [CompletedPart(1, '"e"')]
        )

    # presign_get / presign_post when unstarted network provider fails
    net_unstarted = S3FileStorage(
        S3Settings(bucket="photos", endpoint=ENDPOINT),
        credential_provider=DefaultCredentialChain(
            env={"AWS_EC2_METADATA_DISABLED": "true"}, use_imds=False
        ),
    )
    with pytest.raises(StorageAccessDenied):
        net_unstarted.presign_get("k")
    with pytest.raises(StorageAccessDenied):
        net_unstarted.presign_post("k")

    # _save_stream_threaded: task_future.done() break + source exception abort
    part = 5 * 1024 * 1024

    def _run_threaded_failures() -> None:
        threaded_st = _storage(lambda *_: (500, {}, b""))
        with threaded_st:

            def two_chunks() -> Iterator[bytes]:
                yield b"a" * 10
                time.sleep(0.05)
                yield b"b" * 10

            with pytest.raises(FileTooLarge):
                threaded_st.save_stream(two_chunks(), max_bytes=1)

            def broken_source() -> Iterator[bytes]:
                yield b"a"
                raise RuntimeError("source-broken")

            with pytest.raises(RuntimeError, match="source-broken"):
                threaded_st.save_stream(broken_source())

    await asyncio.to_thread(_run_threaded_failures)

    # MAX_PART_NUMBER exceeded -> FileTooLarge (in full-part loop and in trailing buf)
    monkeypatch.setattr("hinoki.s3.MAX_PART_NUMBER", 1)
    mp_st = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=part,
        ),
        client=_fake_client(
            lambda m, p, *_: (
                (
                    200,
                    {},
                    b"<InitiateMultipartUploadResult><UploadId>u1</UploadId></InitiateMultipartUploadResult>",
                )
                if "uploads" in p
                else (
                    200,
                    {},
                    b'<CompleteMultipartUploadResult><ETag>"c"</ETag></CompleteMultipartUploadResult>',
                )
                if "uploadId=" in p and m == "POST"
                else (200, {"etag": '"e"'}, b"")
            )
        ),
        clock=FixedClock,
    )
    with pytest.raises(FileTooLarge):
        await mp_st.asave_stream(_async_chunks([b"a" * part, b"b" * part]))
    with pytest.raises(FileTooLarge):
        await mp_st.asave_stream(_async_chunks([b"a" * part, b"tail"]))

    # MAX_LIST_PAGES exceeded -> StorageUnavailable
    monkeypatch.setattr("hinoki.s3.MAX_LIST_PAGES", 2)
    page_counter = 0

    def infinite_pages(*_: object) -> tuple[int, dict[str, str], bytes]:
        nonlocal page_counter
        page_counter += 1
        return (
            200,
            {},
            f"<ListBucketResult><IsTruncated>true</IsTruncated><NextContinuationToken>t{page_counter}</NextContinuationToken></ListBucketResult>".encode(),
        )

    inf_obj = _storage(infinite_pages)
    with pytest.raises(StorageUnavailable):
        _ = [o async for o in inf_obj.alist_objects()]
    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(lambda: list(inf_obj.list_objects()))

    ver_counter = 0

    def infinite_ver_pages(*_: object) -> tuple[int, dict[str, str], bytes]:
        nonlocal ver_counter
        ver_counter += 1
        return (
            200,
            {},
            f"<ListVersionsResult><IsTruncated>true</IsTruncated><NextKeyMarker>k{ver_counter}</NextKeyMarker></ListVersionsResult>".encode(),
        )

    inf_ver = _storage(infinite_ver_pages)
    with pytest.raises(StorageUnavailable):
        _ = [v async for v in inf_ver.alist_object_versions()]
    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(lambda: list(inf_ver.list_object_versions()))


async def _async_chunks(items: list[bytes]) -> AsyncIterator[bytes]:
    for item in items:
        yield item
