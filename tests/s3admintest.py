"""S3 objects, presigned POST/HEAD/DELETE, retries, addressing and bucket admin."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, tzinfo
from typing import Self
from urllib.parse import parse_qs, urlsplit

import pytest

from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.s3 import S3FileStorage, S3Settings
from hinoki.storage import StorageError, StorageUnavailable

ACCESS = "AKIATESTSYNTHETIC00"
SECRET = "synthetic-secret-access-key-value"
ENDPOINT = "http://127.0.0.1:9000"


class FixedClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


class AdminFakeS3:
    def __init__(self) -> None:
        self.buckets: dict[str, str] = {"photos": "Disabled", "archive": "Enabled"}
        self.objects: dict[str, dict[str, tuple[bytes, dict[str, str]]]] = {
            "photos": {},
            "archive": {},
        }
        self.tags: dict[tuple[str, str], dict[str, str]] = {}
        self.versions: dict[str, list[tuple[str, str, bytes, bool]]] = {}
        self.requests: list[tuple[str, str, str, dict[str, str]]] = []
        self.transient_failures: list[tuple[int, bytes]] = []
        self.corrupt_checksum = False

    async def __call__(
        self,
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
        body = b"".join(chunks)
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
        method = str(scope["method"])
        path = str(scope["path"])
        raw_qs_obj = scope.get("query_string")
        raw_qs = raw_qs_obj.decode() if isinstance(raw_qs_obj, bytes) else ""
        self.requests.append((method, path, raw_qs, headers))
        if self.transient_failures:
            status, payload = self.transient_failures.pop(0)
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", b"application/xml")],
                }
            )
            await send({"type": "http.response.body", "body": payload})
            return
        qs = parse_qs(raw_qs, keep_blank_values=True)
        status, out, payload = self.dispatch(method, path, qs, headers, body)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in out.items()],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    def dispatch(
        self,
        method: str,
        path: str,
        qs: dict[str, list[str]],
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if path == "/" and method == "GET" and not qs:
            items = "".join(
                f"<Bucket><Name>{name}</Name><CreationDate>2026-12-14T00:00:00Z</CreationDate></Bucket>"
                for name in sorted(self.buckets)
            )
            return (
                200,
                {"content-type": "application/xml"},
                (
                    f"<ListAllMyBucketsResult><Buckets>{items}</Buckets></ListAllMyBucketsResult>"
                ).encode(),
            )

        parts = path.lstrip("/").split("/", 1)
        bucket = parts[0]
        key = parts[1] if len(parts) > 1 else ""

        if not key:
            return self._bucket_op(method, bucket, qs, body)
        return self._object_op(method, bucket, key, qs, headers, body)

    def _bucket_op(
        self, method: str, bucket: str, qs: dict[str, list[str]], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if "versioning" in qs:
            return self._versioning_op(method, bucket, body)
        if "versions" in qs and method == "GET":
            return self._versions_op(bucket)
        if "delete" in qs and method == "POST":
            return self._batch_delete_op(bucket, body)
        if "list-type" in qs and method == "GET":
            return self._list_v2(bucket, qs)
        if method == "HEAD":
            return (200 if bucket in self.buckets else 404), {}, b""
        if method == "PUT":
            self.buckets.setdefault(bucket, "Disabled")
            self.objects.setdefault(bucket, {})
            return 200, {}, b""
        if method == "DELETE":
            self.buckets.pop(bucket, None)
            self.objects.pop(bucket, None)
            return 204, {}, b""
        return 404, {}, b""

    def _versioning_op(
        self, method: str, bucket: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if bucket not in self.buckets:
            return 404, {}, b""
        if method == "GET":
            status = self.buckets[bucket]
            inner = f"<Status>{status}</Status>" if status != "Disabled" else ""
            xml = f"<VersioningConfiguration>{inner}</VersioningConfiguration>"
            return 200, {}, xml.encode()
        if method == "PUT":
            self.buckets[bucket] = "Enabled" if b"Enabled" in body else "Suspended"
            return 200, {}, b""
        return 404, {}, b""

    def _versions_op(self, bucket: str) -> tuple[int, dict[str, str], bytes]:
        items = "".join(
            f"<Version><Key>{k}</Key><VersionId>{vid}</VersionId>"
            f"<IsLatest>{str(is_latest).lower()}</IsLatest>"
            f'<Size>{len(data)}</Size><ETag>"v1"</ETag></Version>'
            for k, vid, data, is_latest in self.versions.get(bucket, [])
        )
        xml = (
            f"<ListVersionsResult><IsTruncated>false</IsTruncated>"
            f"{items}</ListVersionsResult>"
        )
        return 200, {}, xml.encode()

    def _batch_delete_op(
        self, bucket: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        deleted = ""
        for segment in body.split(b"<Key>")[1:]:
            k = segment.split(b"</Key>")[0].decode()
            self.objects.get(bucket, {}).pop(k, None)
            deleted += f"<Deleted><Key>{k}</Key></Deleted>"
        return 200, {}, f"<DeleteResult>{deleted}</DeleteResult>".encode()

    def _list_v2(
        self, bucket: str, qs: dict[str, list[str]]
    ) -> tuple[int, dict[str, str], bytes]:
        prefix = qs.get("prefix", [""])[0]
        delimiter = qs.get("delimiter", [""])[0]
        max_keys = int(qs.get("max-keys", ["1000"])[0])
        token = qs.get("continuation-token", [""])[0]
        keys = sorted(k for k in self.objects.get(bucket, {}) if k.startswith(prefix))
        prefixes: set[str] = set()
        filtered: list[str] = []
        for k in keys:
            rest = k[len(prefix) :]
            if delimiter and delimiter in rest:
                prefixes.add(prefix + rest.split(delimiter, 1)[0] + delimiter)
            else:
                filtered.append(k)
        start = int(token) if token else 0
        page = filtered[start : start + max_keys]
        is_trunc = start + max_keys < len(filtered)
        next_tok = (
            f"<NextContinuationToken>{start + max_keys}</NextContinuationToken>"
            if is_trunc
            else ""
        )
        contents = "".join(
            f"<Contents><Key>{k}</Key><Size>{len(self.objects[bucket][k][0])}</Size>"
            f'<ETag>"e"</ETag><LastModified>2026-12-14T12:00:00Z</LastModified></Contents>'
            for k in page
        )
        cp = "".join(
            f"<CommonPrefixes><Prefix>{p}</Prefix></CommonPrefixes>"
            for p in sorted(prefixes)
        )
        return (
            200,
            {},
            (
                f"<ListBucketResult><IsTruncated>{str(is_trunc).lower()}</IsTruncated>"
                f"{next_tok}{contents}{cp}</ListBucketResult>"
            ).encode(),
        )

    def _object_op(
        self,
        method: str,
        bucket: str,
        key: str,
        qs: dict[str, list[str]],
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if "tagging" in qs:
            return self._tagging_op(method, bucket, key, body)
        if method == "PUT" and "x-amz-copy-source" in headers:
            return self._copy_op(bucket, key, headers)
        if method == "PUT":
            return self._put_op(bucket, key, headers, body)
        if method == "HEAD":
            return self._head_op(bucket, key)
        if method == "DELETE":
            return self._delete_op(bucket, key, qs)
        return 404, {}, b""

    def _tagging_op(
        self, method: str, bucket: str, key: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "GET":
            tags = self.tags.get((bucket, key), {})
            inner = "".join(
                f"<Tag><Key>{k}</Key><Value>{v}</Value></Tag>"
                for k, v in sorted(tags.items())
            )
            return 200, {}, f"<Tagging><TagSet>{inner}</TagSet></Tagging>".encode()
        if method == "PUT":
            parsed: dict[str, str] = {}
            for seg in body.split(b"<Tag>")[1:]:
                tk = seg.split(b"<Key>")[1].split(b"</Key>")[0].decode()
                tv = seg.split(b"<Value>")[1].split(b"</Value>")[0].decode()
                parsed[tk] = tv
            self.tags[(bucket, key)] = parsed
            return 200, {}, b""
        if method == "DELETE":
            self.tags.pop((bucket, key), None)
            return 204, {}, b""
        return 404, {}, b""

    def _copy_op(
        self, bucket: str, key: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        src = headers["x-amz-copy-source"].lstrip("/")
        src_bucket, src_key = src.split("/", 1)
        src_data, src_meta = self.objects[src_bucket][src_key]
        directive = headers.get("x-amz-metadata-directive")
        meta = dict(src_meta) if directive != "REPLACE" else dict(headers)
        self.objects[bucket][key] = (src_data, meta)
        xml = (
            b'<CopyObjectResult><ETag>"copied"</ETag>'
            b"<LastModified>2026-12-14T12:00:00Z</LastModified></CopyObjectResult>"
        )
        return 200, {"x-amz-version-id": "v-copy-1"}, xml

    def _put_op(
        self, bucket: str, key: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        self.objects[bucket][key] = (body, dict(headers))
        vid = f"v-{len(self.versions.get(bucket, [])) + 1}"
        self.versions.setdefault(bucket, []).append((key, vid, body, True))
        out = {"etag": '"put-etag"', "x-amz-version-id": vid}
        if "x-amz-checksum-sha256" in headers:
            out["x-amz-checksum-sha256"] = (
                "AAAA" if self.corrupt_checksum else headers["x-amz-checksum-sha256"]
            )
        return 200, out, b""

    def _head_op(self, bucket: str, key: str) -> tuple[int, dict[str, str], bytes]:
        if key not in self.objects.get(bucket, {}):
            return 404, {}, b""
        data, meta = self.objects[bucket][key]
        out = {
            "content-length": str(len(data)),
            "content-type": meta.get("content-type", "application/octet-stream"),
            "etag": '"head-etag"',
            "last-modified": "Mon, 14 Dec 2026 12:00:00 GMT",
            "x-amz-version-id": "v-1",
            **{k: v for k, v in meta.items() if k.startswith("x-amz-meta-")},
        }
        return 200, out, b""

    def _delete_op(
        self, bucket: str, key: str, qs: dict[str, list[str]]
    ) -> tuple[int, dict[str, str], bytes]:
        if "versionId" in qs:
            vid = qs["versionId"][0]
            self.versions[bucket] = [
                row
                for row in self.versions.get(bucket, [])
                if not (row[0] == key and row[1] == vid)
            ]
        else:
            self.objects.get(bucket, {}).pop(key, None)
        return 204, {}, b""


def make_storage(fake: AdminFakeS3, *, retries: int = 3) -> S3FileStorage:
    return S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=retries,
            retry_base_delay=0.001,
            retry_max_delay=0.01,
            retry_deadline=5.0,
        ),
        client=HTTPClient.fake(app=fake),
        clock=FixedClock,
    )


async def test_list_objects_head_copy_delete_batch_and_put_options() -> None:
    fake = AdminFakeS3()
    storage = make_storage(fake)

    saved = await storage.aput_object(
        "docs/a.txt",
        b"alpha",
        content_type="text/plain",
        cache_control="max-age=60",
        content_disposition="inline",
        metadata={"author": "alice"},
        tags={"env": "test"},
        acl="private",
        sse="aws:kms",
        sse_kms_key_id="arn:aws:kms:us-east-1:123:key/abc",
        storage_class="STANDARD_IA",
        checksum_sha256=True,
    )
    assert saved.size == 5
    put_headers = fake.requests[-1][3]
    assert put_headers["cache-control"] == "max-age=60"
    assert put_headers["x-amz-server-side-encryption"] == "aws:kms"
    assert (
        put_headers["x-amz-server-side-encryption-aws-kms-key-id"]
        == "arn:aws:kms:us-east-1:123:key/abc"
    )
    assert put_headers["x-amz-storage-class"] == "STANDARD_IA"
    expected_b64 = base64.b64encode(hashlib.sha256(b"alpha").digest()).decode()
    assert put_headers["x-amz-checksum-sha256"] == expected_b64

    await storage.aput_object("docs/b.txt", b"beta")
    await storage.aput_object("docs/sub/c.txt", b"gamma")

    head = await storage.ahead_object("docs/a.txt")
    assert head.size == 5
    assert head.content_type == "text/plain"
    assert head.metadata["author"] == "alice"
    assert head.version_id == "v-1"

    items = [item async for item in storage.alist_objects(prefix="docs/", max_keys=1)]
    assert [item.key for item in items] == [
        "docs/a.txt",
        "docs/b.txt",
        "docs/sub/c.txt",
    ]

    page = await storage.alist_objects_page(prefix="docs/", delimiter="/")
    assert [item.key for item in page.contents] == ["docs/a.txt", "docs/b.txt"]
    assert page.common_prefixes == ("docs/sub/",)

    copied = await storage.acopy_object(
        "docs/a.txt",
        "docs/a-copy.txt",
        metadata_directive="REPLACE",
        metadata={"author": "bob"},
    )
    assert copied.version_id == "v-copy-1"
    assert fake.objects["photos"]["docs/a-copy.txt"][1]["x-amz-meta-author"] == "bob"

    deleted = await storage.adelete_objects(["docs/a.txt", "docs/b.txt"])
    assert sorted(d.key for d in deleted.deleted) == ["docs/a.txt", "docs/b.txt"]

    # Checksum mismatch raises StorageError
    fake.corrupt_checksum = True
    with pytest.raises(StorageError):
        await storage.aput_object("docs/bad.txt", b"data", checksum_sha256=True)


async def test_bucket_versioning_and_tagging_admin() -> None:
    fake = AdminFakeS3()
    storage = make_storage(fake)

    assert await storage.ahead_bucket("photos")
    assert not await storage.ahead_bucket("missing-bucket")
    await storage.acreate_bucket("new-bucket", region="eu-west-1")
    assert await storage.ahead_bucket("new-bucket")
    buckets = await storage.alist_buckets()
    assert "new-bucket" in [b.name for b in buckets]
    await storage.adelete_bucket("new-bucket")
    assert not await storage.ahead_bucket("new-bucket")

    assert await storage.aget_bucket_versioning() == "Disabled"
    await storage.aput_bucket_versioning("Enabled")
    assert await storage.aget_bucket_versioning() == "Enabled"

    await storage.aput_object("v/file.txt", b"v1")
    versions = [v async for v in storage.alist_object_versions(prefix="v/")]
    assert len(versions) == 1
    assert await storage.adelete_object_version("v/file.txt", versions[0].version_id)
    assert [v async for v in storage.alist_object_versions(prefix="v/")] == []

    await storage.aput_object_tagging("v/file.txt", {"team": "core"})
    assert await storage.aget_object_tagging("v/file.txt") == {"team": "core"}
    await storage.adelete_object_tagging("v/file.txt")
    assert await storage.aget_object_tagging("v/file.txt") == {}


def test_presign_all_methods_post_and_dualstack() -> None:
    storage = S3FileStorage(
        S3Settings(
            bucket="my-bucket",
            region="eu-west-1",
            dualstack=True,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
        ),
        clock=FixedClock,
    )
    get = storage.presign_get(
        "ab/cd",
        response_content_disposition='attachment; filename="x.txt"',
        response_content_type="text/plain",
    )
    assert (
        urlsplit(get.url).hostname == "my-bucket.s3.dualstack.eu-west-1.amazonaws.com"
    )
    assert "response-content-disposition=" in get.url
    assert "response-content-type=" in get.url

    head = storage.presign_head("ab/cd")
    assert head.method == "HEAD"
    delete = storage.presign_delete("ab/cd")
    assert delete.method == "DELETE"

    post = storage.presign_post(
        "ab/cd",
        content_type="image/png",
        min_content_length=1,
        max_content_length=1024,
        acl="private",
        metadata={"owner": "u1"},
    )
    assert post.url == "https://my-bucket.s3.dualstack.eu-west-1.amazonaws.com/"
    assert post.fields["key"] == "ab/cd"
    assert post.fields["Content-Type"] == "image/png"
    assert "Policy" in post.fields
    assert "X-Amz-Signature" in post.fields


async def test_retries_on_slowdown_and_429() -> None:
    fake = AdminFakeS3()
    fake.transient_failures = [
        (429, b"<Error><Code>SlowDown</Code></Error>"),
        (503, b"<Error><Code>ServiceUnavailable</Code></Error>"),
    ]
    storage = make_storage(fake, retries=3)
    assert await storage.ahead_bucket("photos")
    assert len(fake.requests) == 3

    fake.transient_failures = [
        (429, b"<Error><Code>SlowDown</Code></Error>"),
        (503, b"<Error><Code>ServiceUnavailable</Code></Error>"),
        (503, b"<Error><Code>ServiceUnavailable</Code></Error>"),
    ]
    with pytest.raises(StorageUnavailable):
        await storage.ahead_bucket("photos")
