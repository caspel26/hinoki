"""Focused edge-case and sync-twin tests for 100% S3 branch coverage."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from io import BytesIO
from pathlib import Path
from typing import Self

import pytest

from hinoki.core import ClientConnectError
from hinoki.fields import Secret
from hinoki.http.clients import ClientResponse, HTTPClient
from hinoki.s3 import (
    AssumeRoleCredentialProvider,
    CompletedPart,
    ContainerCredentialProvider,
    Credentials,
    DefaultCredentialChain,
    IMDSv2CredentialProvider,
    ProfileCredentialProvider,
    S3FileStorage,
    S3Settings,
    StaticCredentialProvider,
    WebIdentityCredentialProvider,
)
from hinoki.s3_credentials import (
    CredentialProvider,
    _CachedProvider,
    _parse_json_credentials,
    _parse_sts_credentials,
    _read_secret_file,
    _sts_target,
)
from hinoki.s3_helpers import (
    _check_s3_key,
    _copy_headers,
    _LoopThread,
    _total_size,
    _valid_rest_chunk,
)
from hinoki.s3_retry import RetryPolicy, _error_code, _sleep_backoff, run_with_retry
from hinoki.s3_types import (
    _parse_http_dt,
    _parse_iso_dt,
    _parse_xml,
    _xml_dict,
    _xml_int,
    _xml_list,
)
from hinoki.storage import (
    FileTooLarge,
    InvalidStorageKey,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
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


def test_settings_and_types_edge_cases() -> None:
    bad_cases: list[Callable[[], S3Settings]] = [
        lambda: S3Settings(bucket="photos", region="BAD_REGION"),
        lambda: S3Settings(bucket="photos", endpoint="ftp://127.0.0.1:9000"),
        lambda: S3Settings(bucket="photos", endpoint="http://127.0.0.1:9000/bad"),
        lambda: S3Settings(bucket="photos", sts_endpoint="http://bad.example.com"),
        lambda: S3Settings(bucket="photos", access_key_id=Secret(ACCESS)),
        lambda: S3Settings(bucket="photos", secret_access_key=Secret(SECRET)),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_file_bytes=-1,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            chunk_bytes=1024,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=1024,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_concurrency=0,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_threshold_bytes=-1,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_multipart_bytes=-1,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_connections=0,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=0,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retry_deadline=0.0,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retry_base_delay=0.0,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retry_max_delay=0.01,
        ),
        lambda: S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            presign_max_seconds=0,
        ),
    ]
    for make in bad_cases:
        with pytest.raises(ValueError, match=r".+"):
            make()

    valid_sts = S3Settings(
        bucket="photos", sts_endpoint="https://sts.us-east-1.amazonaws.com"
    )
    assert valid_sts.sts_endpoint is not None

    assert _parse_xml(b"") == {}
    assert _parse_xml(b"<root>text</root>") == {}
    with pytest.raises(StorageError):
        _parse_xml(b"<broken")
    assert _xml_int({"a": "abc"}, "a", 7) == 7
    assert _xml_list({"a": "not-list"}, "a") == []
    assert _xml_dict({"a": "not-dict"}, "a") == {}
    assert _parse_iso_dt("") is None
    assert _parse_iso_dt("not-a-date") is None
    assert _parse_iso_dt("2026-12-14T12:00:00") == datetime(
        2026, 12, 14, 12, 0, 0, tzinfo=UTC
    )
    assert _parse_http_dt("") is None
    assert _parse_http_dt("not-http-date") is None
    assert _parse_http_dt("Mon, 14 Dec 2026 12:00:00") == datetime(
        2026, 12, 14, 12, 0, 0, tzinfo=UTC
    )


def test_helpers_and_loop_thread_edge_cases() -> None:
    for bad in ("", "/abs", "a/../b", "a/./b", "a\x00b", "x" * 1025):
        with pytest.raises(InvalidStorageKey):
            _check_s3_key(bad)

    copy_h = _copy_headers(
        "src",
        "k",
        {
            "source_version_id": "v1",
            "tagging_directive": "REPLACE",
            "content_type": "text/plain",
        },
    )
    assert copy_h["x-amz-copy-source"] == "/src/k?versionId=v1"
    assert copy_h["x-amz-tagging-directive"] == "REPLACE"
    assert copy_h["content-type"] == "text/plain"

    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            session_token=Secret("tok"),
        ),
        clock=FixedClock,
    )
    plain_post = storage.presign_post("k")
    assert plain_post.fields["key"] == "k"
    plain_put = storage.presign_put("k")
    assert plain_put.headers == {}

    post = storage.presign_post(
        "k",
        content_type_starts_with="image/",
        min_content_length=10,
        success_action_status="201",
        conditions=[{"x-custom": "1"}],
    )
    assert post.fields["X-Amz-Security-Token"] == "tok"
    assert post.fields["success_action_status"] == "201"
    with pytest.raises(ValueError, match="media type"):
        storage.presign_post("k", content_type="bad type")
    with pytest.raises(ValueError, match="content-length-range"):
        storage.presign_post("k", min_content_length=100, max_content_length=10)

    lt = _LoopThread()
    lt.stop()  # not started
    lt.start()
    try:

        async def fail() -> None:
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            lt.run(fail())

        async def sleepy() -> None:
            await asyncio.sleep(10)

        asyncio.run_coroutine_threadsafe(sleepy(), lt.loop)
    finally:
        lt.stop()


async def test_retry_edge_cases() -> None:
    assert _error_code(b"plain") == ""
    assert _error_code(b"<Code>broken") == ""

    async def send_400() -> ClientResponse:
        return ClientResponse(
            400, {}, b"<Error><Code>BadRequest</Code></Error>", "http://127.0.0.1"
        )

    policy = RetryPolicy(
        max_attempts=2, base_delay=0.001, max_delay=0.01, total_deadline=0.0
    )
    resp = await run_with_retry(policy, "GET", send_400)
    assert resp.status == 400

    async def send_503() -> ClientResponse:
        return ClientResponse(503, {}, b"", "http://127.0.0.1")

    resp2 = await run_with_retry(policy, "GET", send_503)
    assert resp2.status == 503

    async def send_connect_err() -> ClientResponse:
        raise ClientConnectError("http://127.0.0.1", "refused")

    with pytest.raises(StorageUnavailable):
        await run_with_retry(policy, "GET", send_connect_err)

    policy_long = RetryPolicy(
        max_attempts=2, base_delay=0.001, max_delay=0.01, total_deadline=5.0
    )
    calls = 0

    async def fail_once() -> ClientResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ClientConnectError("http://127.0.0.1", "refused")
        return ClientResponse(200, {}, b"ok", "http://127.0.0.1")

    ok = await run_with_retry(policy_long, "GET", fail_once)
    assert ok.status == 200


async def test_credential_provider_error_branches(tmp_path: Path) -> None:
    creds = Credentials(Secret(ACCESS), Secret(SECRET))
    assert not creds.is_expired()
    exp = Credentials(
        Secret(ACCESS),
        Secret(SECRET),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    assert not exp.is_expired()

    empty_file = tmp_path / "empty"
    empty_file.write_text("  ")
    assert _read_secret_file(str(empty_file)) is None
    assert _read_secret_file(str(tmp_path / "missing")) is None

    assert _sts_target("us-east-1", "http://127.0.0.1:8080").host == "127.0.0.1:8080"
    assert (
        _sts_target("us-east-1", "https://sts.example.com:443").host
        == "sts.example.com"
    )

    with pytest.raises(StorageAccessDenied):
        _parse_sts_credentials(b"<AssumeRoleResponse/>", "AssumeRoleResult")
    for bad_json in (b"{bad", b"[]", b"{}"):
        with pytest.raises(StorageAccessDenied):
            _parse_json_credentials(bad_json)

    base = CredentialProvider()
    with pytest.raises(NotImplementedError):
        await base.aresolve()
    with pytest.raises(StorageUnavailable):
        base.resolve_sync()

    # Failing network providers
    fail_client = _fake_client(lambda *_: (500, {}, b"err"))

    async def boom_app(*_: object) -> None:
        raise ClientConnectError("http://127.0.0.1", "err")

    boom_client = HTTPClient.fake(app=boom_app)

    assume = AssumeRoleCredentialProvider(
        StaticCredentialProvider(Secret(ACCESS), Secret(SECRET)), "arn:role"
    )
    with pytest.raises(StorageUnavailable):
        assume.resolve_sync()
    with pytest.raises(StorageUnavailable):
        await assume.aresolve(None)
    with pytest.raises(StorageAccessDenied):
        await assume.aresolve(fail_client)
    with pytest.raises(StorageUnavailable):
        await assume.aresolve(boom_client)

    tok_file = tmp_path / "jwt"
    tok_file.write_text("jwt-token")
    web = WebIdentityCredentialProvider("arn:role", tok_file)
    with pytest.raises(StorageAccessDenied):
        await web.aresolve(fail_client)
    with pytest.raises(StorageUnavailable):
        await web.aresolve(boom_client)
    missing_web = WebIdentityCredentialProvider("arn:role", tmp_path / "nope")
    with pytest.raises(StorageAccessDenied):
        await missing_web.aresolve(fail_client)

    ecs = ContainerCredentialProvider(
        env={"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "v2/creds"}
    )
    with pytest.raises(StorageAccessDenied):
        await ecs.aresolve(fail_client)
    with pytest.raises(StorageUnavailable):
        await ecs.aresolve(boom_client)
    with pytest.raises(StorageAccessDenied):
        await ContainerCredentialProvider(env={}).aresolve(fail_client)
    with pytest.raises(StorageAccessDenied):
        await ContainerCredentialProvider(
            env={"AWS_CONTAINER_CREDENTIALS_FULL_URI": "ftp://bad"}
        ).aresolve(fail_client)


async def test_imds_error_branches() -> None:
    fail_client = _fake_client(lambda *_: (500, {}, b"err"))

    async def boom_app(*_: object) -> None:
        raise ClientConnectError("http://127.0.0.1", "err")

    boom_client = HTTPClient.fake(app=boom_app)
    imds = IMDSv2CredentialProvider(env={})
    with pytest.raises(StorageAccessDenied):
        await imds.aresolve(fail_client)
    with pytest.raises(StorageUnavailable):
        await imds.aresolve(boom_client)

    role_only_imds = _fake_client(
        lambda m, *_args: (200, {}, b"tok") if m == "PUT" else (500, {}, b"")
    )
    with pytest.raises(StorageAccessDenied):
        await imds.aresolve(role_only_imds)

    bad_creds_imds = _fake_client(
        lambda m, p, *_: (
            (200, {}, b"tok")
            if m == "PUT"
            else ((200, {}, b"role") if p.endswith("/") else (500, {}, b""))
        )
    )
    with pytest.raises(StorageAccessDenied):
        await imds.aresolve(bad_creds_imds)


async def test_imds_and_chain_edge_cases(tmp_path: Path) -> None:
    fail_client = _fake_client(lambda *_: (500, {}, b"err"))

    # Profile & DefaultCredentialChain
    cfg = tmp_path / "config"
    cfg.write_text("[profile r]\nrole_arn = arn:r\n")
    prof = ProfileCredentialProvider(
        profile="r", credentials_file=tmp_path / "none", config_file=cfg
    )
    with pytest.raises(StorageUnavailable):
        prof.resolve_sync()

    chain = DefaultCredentialChain(
        env={"AWS_EC2_METADATA_DISABLED": "true"},
        role_arn="arn:r",
        use_imds=False,
    )
    with pytest.raises(StorageAccessDenied):
        chain.resolve_sync()
    with pytest.raises(StorageAccessDenied):
        await chain.aresolve(fail_client)

    ok_chain = DefaultCredentialChain(
        static=StaticCredentialProvider(Secret(ACCESS), Secret(SECRET)),
        use_imds=False,
    )
    assert ok_chain.resolve_sync().access_key_id.reveal() == ACCESS
    assert ok_chain.resolve_sync().access_key_id.reveal() == ACCESS


def _sync_twins_handler(
    objects: dict[str, bytes], buckets: set[str], versioning: str
) -> Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]]:
    def _admin_sub(
        method: str, path: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes] | None:
        if "uploads" in path:
            if b"empty-id" in body or path.startswith("/photos/emptyid"):
                return 200, {}, b"<InitiateMultipartUploadResult/>"
            return (
                200,
                {},
                b"<InitiateMultipartUploadResult><UploadId>u1</UploadId></InitiateMultipartUploadResult>",
            )
        if "uploadId=u1" in path:
            if method == "PUT":
                return 200, {"etag": '"e1"'}, b""
            if method == "GET":
                return (
                    200,
                    {},
                    b'<ListPartsResult><IsTruncated>false</IsTruncated><Part><PartNumber>1</PartNumber><ETag>"e1"</ETag><Size>3</Size></Part></ListPartsResult>',
                )
            if method == "POST":
                return (
                    200,
                    {},
                    b'<CompleteMultipartUploadResult><ETag>"c1"</ETag></CompleteMultipartUploadResult>',
                )
            return 204, {}, b""
        if "versioning" in path:
            if method == "GET":
                return (
                    200,
                    {},
                    f"<VersioningConfiguration><Status>{versioning}</Status></VersioningConfiguration>".encode(),
                )
            return 200, {}, b""
        return None

    def _query_sub(method: str, path: str) -> tuple[int, dict[str, str], bytes] | None:
        if "versions" in path:
            return (
                200,
                {},
                b"<ListVersionsResult><IsTruncated>false</IsTruncated><DeleteMarker><Key>k</Key><VersionId>dm1</VersionId><IsLatest>true</IsLatest></DeleteMarker></ListVersionsResult>",
            )
        if "tagging" in path:
            if method == "GET":
                return (
                    200,
                    {},
                    b"<Tagging><TagSet><Tag><Key>a</Key><Value>b</Value></Tag></TagSet></Tagging>",
                )
            return 200 if method == "PUT" else 204, {}, b""
        if "list-type=2" in path:
            if "continuation-token=p2" in path:
                return (
                    200,
                    {},
                    b'<ListBucketResult><IsTruncated>false</IsTruncated><Contents><Key>k2</Key><Size>1</Size><ETag>"e"</ETag></Contents></ListBucketResult>',
                )
            return (
                200,
                {},
                b'<ListBucketResult><IsTruncated>true</IsTruncated><NextContinuationToken>p2</NextContinuationToken><Contents><Key>k1</Key><Size>1</Size><ETag>"e"</ETag></Contents></ListBucketResult>',
            )
        if "delete=" in path:
            return (
                200,
                {},
                b"<DeleteResult><Error><Key>bad</Key><Code>AccessDenied</Code></Error></DeleteResult>",
            )
        return None

    def handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/" and method == "GET":
            return (
                200,
                {},
                b"<ListAllMyBucketsResult><Buckets><Bucket><Name>photos</Name></Bucket></Buckets></ListAllMyBucketsResult>",
            )
        if (res := _admin_sub(method, path, body)) is not None:
            return res
        if (res := _query_sub(method, path)) is not None:
            return res
        if path in {"/photos/", "/other/"}:
            bname = path.strip("/")
            if method == "HEAD":
                return (200 if bname in buckets else 404), {}, b""
            if method == "PUT":
                buckets.add(bname)
                return 200, {}, b""
            if method == "DELETE":
                buckets.discard(bname)
                return 204, {}, b""
        key = path.split("?", maxsplit=1)[0].removeprefix("/photos/")
        if method == "PUT":
            objects[key] = body
            return 200, {}, b'<CopyObjectResult><ETag>"cp"</ETag></CopyObjectResult>'
        if method == "HEAD":
            return (
                (200, {"content-length": str(len(objects[key]))}, b"")
                if key in objects
                else (404, {}, b"")
            )
        if method == "DELETE":
            if "versionId=missing" in path:
                return 404, {}, b""
            objects.pop(key, None)
            return 204, {}, b""
        return 404, {}, b""

    return handler


def test_all_sync_twins_and_remaining_branches() -> None:
    objects: dict[str, bytes] = {}
    buckets = {"photos"}
    client = _fake_client(_sync_twins_handler(objects, buckets, "Suspended"))
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_file_bytes=200 * 1024,
            multipart_part_bytes=5 * 1024 * 1024,
            multipart_threshold_bytes=100 * 1024,
        ),
        client=client,
        clock=FixedClock,
    )

    with storage:
        with pytest.raises(FileTooLarge):
            storage.put_object("k", b"x" * 10, max_bytes=2)
        storage.put_object("k", b"abc", content_type="text/plain")
        assert storage.head_object("k").size == 3
        assert storage.copy_object("k", "k2").etag == '"cp"'
        assert [o.key for o in storage.list_objects(start_after="a", max_keys=1)] == [
            "k1",
            "k2",
        ]
        assert storage.delete_objects([]).deleted == ()
        res = storage.delete_objects([("k", "v1")])
        assert res.errors[0].code == "AccessDenied"

        up = storage.create_multipart_upload("mp")
        part = storage.upload_part("mp", up.upload_id, 1, b"abc")
        assert (
            len(storage.list_parts("mp", up.upload_id, part_number_marker=0).parts) == 1
        )
        assert (
            storage.complete_multipart_upload("mp", up.upload_id, [part]).etag == '"c1"'
        )
        storage.abort_multipart_upload("mp", up.upload_id)


def test_sync_bucket_admin_and_stream_twins() -> None:
    objects: dict[str, bytes] = {"k": b"abc"}
    buckets = {"photos"}
    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            max_file_bytes=200 * 1024,
            multipart_part_bytes=5 * 1024 * 1024,
            multipart_threshold_bytes=100 * 1024,
        ),
        client=_fake_client(_sync_twins_handler(objects, buckets, "Suspended")),
        clock=FixedClock,
    )
    with storage:
        assert storage.head_bucket()
        storage.create_bucket("other", acl="private")
        assert storage.head_bucket("other")
        assert "photos" in [b.name for b in storage.list_buckets()]
        storage.delete_bucket("other")
        storage.put_bucket_versioning("Suspended")
        assert storage.get_bucket_versioning() == "Suspended"
        assert len(list(storage.list_object_versions(delimiter="/"))) == 1
        assert not storage.delete_object_version("k", "missing")
        storage.put_object_tagging("k", {"a": "b"}, version_id="v1")
        assert storage.get_object_tagging("k", version_id="v1") == {"a": "b"}
        storage.delete_object_tagging("k", version_id="v1")

        # ValueError guards
        with pytest.raises(ValueError, match="part_number"):
            storage.upload_part("mp", "u1", 10001, b"x")
        with pytest.raises(ValueError, match="empty"):
            storage.complete_multipart_upload("mp", "u1", [])
        with pytest.raises(StorageError):
            storage.create_multipart_upload("emptyid")

        # Streaming from BinaryIO with explicit part_bytes and concurrency
        streamed = storage.save_stream(
            BytesIO(b"z" * (5 * 1024 * 1024 + 5)),
            part_bytes=5 * 1024 * 1024,
            concurrency=2,
        )
        assert streamed.size == 5 * 1024 * 1024 + 5

    # Open sync context twice raises
    with storage, pytest.raises(RuntimeError, match="already open"):
        storage.__enter__()


async def test_remaining_s3_and_credential_branches(tmp_path: Path) -> None:
    with pytest.raises(StorageUnavailable):
        _total_size(ClientResponse(200, {}, b"", "http://127.0.0.1"))
    with pytest.raises(StorageUnavailable):
        _total_size(
            ClientResponse(
                206, {"content-range": "bytes 5-9/10"}, b"", "http://127.0.0.1"
            )
        )
    assert not _valid_rest_chunk(
        ClientResponse(206, {}, b"", "http://127.0.0.1"), 0, 10, 20
    )
    assert not _valid_rest_chunk(
        ClientResponse(
            206, {"content-range": "bytes 1-5/20"}, b"abc", "http://127.0.0.1"
        ),
        0,
        10,
        20,
    )

    # _CachedProvider resolve_sync and DefaultCredentialChain
    jwt_file = tmp_path / "jwt"
    jwt_file.write_text("jwt-tok")
    web = WebIdentityCredentialProvider("arn:role", jwt_file)
    sts_ok = _fake_client(
        lambda *_: (
            200,
            {},
            b"<AssumeRoleWithWebIdentityResponse><AssumeRoleWithWebIdentityResult>"
            b"<Credentials><AccessKeyId>AKIAWEB0000000000000</AccessKeyId>"
            b"<SecretAccessKey>sec</SecretAccessKey><SessionToken>tok</SessionToken>"
            b"<Expiration>2099-01-01T00:00:00Z</Expiration></Credentials>"
            b"</AssumeRoleWithWebIdentityResult></AssumeRoleWithWebIdentityResponse>",
        )
    )
    await web.aresolve(sts_ok)
    assert web.resolve_sync().access_key_id.reveal() == "AKIAWEB0000000000000"

    chain_web = DefaultCredentialChain(
        env={
            "AWS_WEB_IDENTITY_TOKEN_FILE": str(jwt_file),
            "AWS_ROLE_ARN": "arn:role",
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/c",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        use_imds=False,
    )
    c_w = await chain_web.aresolve(sts_ok)
    assert c_w.access_key_id.reveal() == "AKIAWEB0000000000000"
    assert (
        await chain_web.aresolve(sts_ok)
    ).access_key_id.reveal() == "AKIAWEB0000000000000"

    # ProfileCredentialProvider with existing config & credentials files + resolve_sync
    creds_f = tmp_path / "creds"
    creds_f.write_text(
        f"[default]\naws_access_key_id={ACCESS}\naws_secret_access_key={SECRET}\n"
    )
    cfg_f = tmp_path / "cfg"
    cfg_f.write_text("[profile p]\nrole_arn=arn:r\nsource_profile=default\n")
    prof_r = ProfileCredentialProvider(
        profile="p", credentials_file=creds_f, config_file=cfg_f
    )
    sts_assume = _fake_client(
        lambda *_: (
            200,
            {},
            b"<AssumeRoleResponse><AssumeRoleResult><Credentials>"
            b"<AccessKeyId>AKIAASS0000000000000</AccessKeyId>"
            b"<SecretAccessKey>sec</SecretAccessKey>"
            b"<Expiration>2099-01-01T00:00:00Z</Expiration>"
            b"</Credentials></AssumeRoleResult></AssumeRoleResponse>",
        )
    )
    await prof_r.aresolve(sts_assume)
    assert prof_r.resolve_sync().access_key_id.reveal() == "AKIAASS0000000000000"

    # Multi-page versions + abort failure + BinaryIO async stream + empty chunks
    page_calls = 0

    def mp_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal page_calls
        if "uploads" in path:
            return (
                200,
                {},
                b"<InitiateMultipartUploadResult><UploadId>u2</UploadId></InitiateMultipartUploadResult>",
            )
        if "uploadId=u2" in path and method == "PUT":
            return (
                (500, {}, b"")
                if "partNumber=4" in path
                else (200, {"etag": '"e"'}, b"")
            )
        if "uploadId=u2" in path and method == "DELETE":
            return 500, {}, b""
        if "versions" in path:
            page_calls += 1
            if page_calls == 1:
                return (
                    200,
                    {},
                    b'<ListVersionsResult><IsTruncated>true</IsTruncated><NextKeyMarker>k1</NextKeyMarker><NextVersionIdMarker>v1</NextVersionIdMarker><Version><Key>k1</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version></ListVersionsResult>',
                )
            return (
                200,
                {},
                b'<ListVersionsResult><IsTruncated>false</IsTruncated><Version><Key>k2</Key><VersionId>v2</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version></ListVersionsResult>',
            )
        if "versioning" in path:
            return 200, {}, b"<VersioningConfiguration/>"
        if method == "GET":
            return 206, {"content-range": "bytes 0-2/3"}, b"abc"
        return 200, {"etag": '"e"'}, b""

    st = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=5 * 1024 * 1024,
            multipart_concurrency=1,
            retries=1,
        ),
        client=_fake_client(mp_handler),
        clock=FixedClock,
    )
    await st.close()  # _owns_client is False
    versions = [v async for v in st.alist_object_versions()]
    assert [v.key for v in versions] == ["k1", "k2"]
    assert await st.aget_bucket_versioning() == "Disabled"

    # BinaryIO in asave_stream + empty chunk in async iterator
    res_bio = await st.asave_stream(BytesIO(b"hello"))
    assert res_bio.size == 5

    async def empty_and_fail() -> AsyncIterator[bytes]:
        yield b""
        for _ in range(4):
            yield b"a" * (5 * 1024 * 1024)

    with pytest.raises(StorageUnavailable):
        await st.asave_stream(empty_and_fail())

    # Streaming download without etag in first chunk
    assert [p async for p in st.astream("k")] == [b"abc"]

    # _run_blocking on running loop raises RuntimeError
    with pytest.raises(RuntimeError, match="await"):
        st.list_buckets()


async def test_storage_lifecycle_and_abort_branches(tmp_path: Path) -> None:
    # Static + role_arn uses DefaultCredentialChain
    role_st = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            role_arn="arn:aws:iam::123456789012:role/r",
        )
    )
    assert isinstance(role_st._provider, DefaultCredentialChain)

    # __exit__ when not entered, close when not started, __enter__ failure
    await role_st.close()
    role_st.__exit__(None, None, None)

    class BrokenStorage(S3FileStorage):
        async def start(self) -> None:
            raise RuntimeError("start-failed")

    broken = BrokenStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        )
    )
    with pytest.raises(RuntimeError, match="start-failed"):
        await asyncio.to_thread(broken.__enter__)

    # _sleep_backoff with 0 remaining and 0 delay
    await _sleep_backoff(RetryPolicy(), 0, time.monotonic() - 1.0)


async def test_remaining_credential_and_stream_edge_cases(tmp_path: Path) -> None:
    jwt_file = tmp_path / "jwt"
    jwt_file.write_text("jwt-tok")
    creds_f = tmp_path / "creds"
    creds_f.write_text(
        f"[default]\naws_access_key_id={ACCESS}\naws_secret_access_key={SECRET}\n"
    )
    sts_ok = _fake_client(
        lambda *_: (
            200,
            {},
            b"<AssumeRoleWithWebIdentityResponse><AssumeRoleWithWebIdentityResult>"
            b"<Credentials><AccessKeyId>AKIAWEB0000000000000</AccessKeyId>"
            b"<SecretAccessKey>sec</SecretAccessKey><SessionToken>tok</SessionToken>"
            b"<Expiration>2099-01-01T00:00:00Z</Expiration></Credentials>"
            b"</AssumeRoleWithWebIdentityResult></AssumeRoleWithWebIdentityResponse>",
        )
    )
    web = WebIdentityCredentialProvider("arn:role", jwt_file)
    await web.aresolve(sts_ok)

    # _valid_rest_chunk with oversized body
    assert not _valid_rest_chunk(
        ClientResponse(
            206, {"content-range": "bytes 0-5/10"}, b"123456", "http://127.0.0.1"
        ),
        0,
        3,
        10,
    )

    # ContainerCredentialProvider with allow_insecure=True
    ecs_insec = ContainerCredentialProvider(
        env={"AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://example.com/creds"},
        allow_insecure=True,
    )
    with pytest.raises(StorageAccessDenied):
        await ecs_insec.aresolve(sts_ok)

    # Expired cached credentials in resolve_sync
    web._cached = Credentials(
        Secret(ACCESS),
        Secret(SECRET),
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    with pytest.raises(StorageUnavailable):
        web.resolve_sync()

    # Double-check lock hit in _CachedProvider
    calls_lock = 0

    async def slow_sts(*_: object) -> None:
        nonlocal calls_lock
        calls_lock += 1
        await asyncio.sleep(0.02)

    class SlowCache(WebIdentityCredentialProvider):
        async def _fetch(self, client: HTTPClient) -> Credentials:
            await slow_sts()
            return Credentials(Secret(ACCESS), Secret(SECRET))

    slow_p = SlowCache("arn:r", jwt_file)
    r1, r2 = await asyncio.gather(slow_p.aresolve(sts_ok), slow_p.aresolve(sts_ok))
    assert r1.access_key_id.reveal() == ACCESS
    assert r2.access_key_id.reveal() == ACCESS
    assert calls_lock == 1

    # ProfileCredentialProvider with cfg missing section & second aresolve
    cfg_other = tmp_path / "cfg_other"
    cfg_other.write_text("[profile other]\nregion=us-east-1\n")
    prof_miss = ProfileCredentialProvider(
        profile="missing", credentials_file=tmp_path / "no_creds", config_file=cfg_other
    )
    with pytest.raises(StorageAccessDenied):
        prof_miss.resolve_sync()
    cfg_r = tmp_path / "cfg_r"
    cfg_r.write_text("[profile p]\nrole_arn=arn:r\nsource_profile=default\n")
    prof_r = ProfileCredentialProvider(
        profile="p", credentials_file=creds_f, config_file=cfg_r
    )
    sts_assume = _fake_client(
        lambda *_: (
            200,
            {},
            b"<AssumeRoleResponse><AssumeRoleResult><Credentials>"
            b"<AccessKeyId>AKIAASS0000000000000</AccessKeyId>"
            b"<SecretAccessKey>sec</SecretAccessKey>"
            b"<Expiration>2099-01-01T00:00:00Z</Expiration>"
            b"</Credentials></AssumeRoleResult></AssumeRoleResponse>",
        )
    )
    await prof_r.aresolve(sts_assume)
    await prof_r.aresolve(sts_assume)  # second call hits self._assumed is not None


async def test_sync_versions_and_multipart_exact(tmp_path: Path) -> None:
    creds_f = tmp_path / "creds"
    creds_f.write_text(
        f"[default]\naws_access_key_id={ACCESS}\naws_secret_access_key={SECRET}\n"
    )
    sts_ok = _fake_client(lambda *_: (200, {}, b""))

    # Sync list_object_versions multi-page
    page_calls = 0

    def sync_ver_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        nonlocal page_calls
        page_calls += 1
        if page_calls == 1:
            return (
                200,
                {},
                b'<ListVersionsResult><IsTruncated>true</IsTruncated><NextKeyMarker>k1</NextKeyMarker><NextVersionIdMarker>v1</NextVersionIdMarker><Version><Key>k1</Key><VersionId>v1</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version></ListVersionsResult>',
            )
        return (
            200,
            {},
            b'<ListVersionsResult><IsTruncated>false</IsTruncated><Version><Key>k2</Key><VersionId>v2</VersionId><IsLatest>true</IsLatest><Size>1</Size><ETag>"e"</ETag></Version></ListVersionsResult>',
        )

    # Run multi-page sync list_object_versions in a thread
    ver_list = await asyncio.to_thread(
        lambda: list(
            S3FileStorage(
                S3Settings(
                    bucket="photos",
                    endpoint=ENDPOINT,
                    access_key_id=Secret(ACCESS),
                    secret_access_key=Secret(SECRET),
                ),
                client=_fake_client(sync_ver_handler),
                clock=FixedClock,
            ).list_object_versions()
        )
    )
    assert len(ver_list) == 2

    # __repr__, _iter_sync_source empty chunk, unstarted sync call, no-static provider
    unstarted = S3FileStorage(S3Settings(bucket="photos"))
    assert "photos" in repr(unstarted)
    with pytest.raises(StorageUnavailable):
        await asyncio.to_thread(unstarted.list_buckets)

    saved_sync_empty = await asyncio.to_thread(
        lambda: S3FileStorage(
            S3Settings(
                bucket="photos",
                endpoint=ENDPOINT,
                access_key_id=Secret(ACCESS),
                secret_access_key=Secret(SECRET),
            ),
            client=_fake_client(lambda *_: (200, {"etag": '"e"'}, b"")),
            clock=FixedClock,
        ).save_stream(iter([b"", b"hi"]))
    )
    assert saved_sync_empty.size == 2

    # _sleep_backoff with delay == 0
    await _sleep_backoff(
        RetryPolicy(base_delay=0.0, max_delay=0.0), 0, time.monotonic() + 10.0
    )

    # presign_get with version_id
    st_pre = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    assert "versionId=v1" in st_pre.presign_get("k", version_id="v1").url

    # _CachedProvider._fetch NotImplementedError
    with pytest.raises(NotImplementedError):
        await _CachedProvider().aresolve(sts_ok)

    # ProfileCredentialProvider when config_file does NOT exist, only credentials_file
    prof_no_cfg = ProfileCredentialProvider(
        profile="default",
        credentials_file=creds_f,
        config_file=tmp_path / "no_cfg",
    )
    assert prof_no_cfg.resolve_sync().access_key_id.reveal() == ACCESS

    # _rest 2-chunk download with empty etag
    def two_chunk_no_etag(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if headers.get("range") == "bytes=0-2":
            return 206, {"content-range": "bytes 0-2/5"}, b"abc"
        return 206, {"content-range": "bytes 3-4/5"}, b"de"

    st_no_etag = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            chunk_bytes=64 * 1024,
        ),
        client=_fake_client(two_chunk_no_etag),
        clock=FixedClock,
    )
    assert [p async for p in st_no_etag.astream("k", chunk_bytes=3)] == [b"abc", b"de"]

    # _stream_multipart exact multiple of part_size and _abort_quietly
    def _mp_ok(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if "uploads" in path:
            return (
                200,
                {},
                b"<InitiateMultipartUploadResult><UploadId>u2</UploadId></InitiateMultipartUploadResult>",
            )
        if "uploadId=u2" in path and method == "PUT":
            return (
                (500, {}, b"")
                if "partNumber=4" in path
                else (200, {"etag": '"e"'}, b"")
            )
        if "uploadId=u2" in path and method == "DELETE":
            return 500, {}, b""
        if "uploadId=u2" in path and method == "POST":
            return (
                200,
                {},
                b'<CompleteMultipartUploadResult><ETag>"c"</ETag></CompleteMultipartUploadResult>',
            )
        return 200, {"etag": '"e"'}, b""

    st_mp = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=5 * 1024 * 1024,
            multipart_concurrency=1,
            retries=1,
        ),
        client=_fake_client(_mp_ok),
        clock=FixedClock,
    )
    exact_saved = await st_mp.asave_stream(
        _async_bytes([b"a" * (5 * 1024 * 1024), b"b" * (5 * 1024 * 1024)])
    )
    assert exact_saved.size == 10 * 1024 * 1024

    # _abort_quietly with empty tasks (FileTooLarge after part 1) and pending task
    st_lim = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=5 * 1024 * 1024,
            max_multipart_bytes=5 * 1024 * 1024 + 1024,
            multipart_concurrency=2,
            retries=1,
        ),
        client=_fake_client(_mp_ok),
        clock=FixedClock,
    )
    with pytest.raises(FileTooLarge):
        await st_lim.asave_stream(
            _async_bytes([b"a" * (5 * 1024 * 1024), b"b" * (20 * 1024)])
        )

    # _abort_quietly with empty tasks and with an already-done task
    await st_mp._abort_quietly([], "k", None)

    async def _done_part() -> CompletedPart:
        return CompletedPart(1, '"e"')

    done_task = asyncio.create_task(_done_part())
    await done_task
    await st_mp._abort_quietly([done_task], "k", None)

    part_no_cs = await st_mp.aupload_part("mp", "u2", 1, b"abc", checksum_sha256=False)
    assert part_no_cs.checksum_sha256 is None


async def _async_bytes(items: list[bytes]) -> AsyncIterator[bytes]:
    for item in items:
        yield item
