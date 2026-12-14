"""S3 storage against a disposable MinIO in Docker on a free loopback port.

Skipped when Docker or the image is unavailable. Only synthetic data; the
container is removed at the end and no other container or port is touched.
"""

import asyncio
import shutil
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime

import pytest

from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.http.stream import Stream
from hinoki.s3 import S3FileStorage, S3Settings
from hinoki.storage import FileTooLarge, StorageAccessDenied, StoredFileNotFound

IMAGE = "bitnamilegacy/minio:latest"
USER = "hinoki-test-user"
PASSWORD = "hinoki-test-password-0123456789"
BUCKET = "hinoki-live"


def docker(*args: str) -> str:
    done = subprocess.run(
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError("docker command failed")
    return done.stdout.strip()


@pytest.fixture(scope="module")
def endpoint() -> Iterator[str]:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    name = f"hinoki-s3-test-{uuid.uuid4().hex[:8]}"
    try:
        docker("image", "inspect", IMAGE)
        docker(
            "run", "-d", "--rm", "--name", name,
            "-p", "127.0.0.1::9000",
            "-e", f"MINIO_ROOT_USER={USER}",
            "-e", f"MINIO_ROOT_PASSWORD={PASSWORD}",
            IMAGE,
        )  # fmt: skip
    except RuntimeError:
        pytest.skip("MinIO image or docker daemon unavailable")
    try:
        port = docker("port", name, "9000/tcp").splitlines()[0].rsplit(":", 1)[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)  # noqa: S607


def settings(endpoint: str, *, secret: str = PASSWORD, prefix: str = "") -> S3Settings:
    return S3Settings(
        bucket=BUCKET,
        endpoint=endpoint,
        access_key_id=Secret(USER),
        secret_access_key=Secret(secret),
        prefix=prefix,
        timeout=10.0,
        chunk_bytes=64 * 1024,
    )


async def make_bucket(endpoint: str) -> None:
    storage = S3FileStorage(settings(endpoint))
    assert storage._signer is not None
    signed = storage._signer.sign_headers(
        "PUT", storage._target, "", {}, b"", datetime.now(UTC)
    )
    async with HTTPClient(allow_private_addresses=True) as client:
        deadline = time.monotonic() + 60
        while True:
            try:
                reply = await client.aput(
                    f"{endpoint}/{BUCKET}/", headers=signed, errors={409: None}
                )
            except Exception:
                reply = None
            if reply is not None and reply.status in {200, 409}:
                return
            assert time.monotonic() < deadline, "MinIO did not become ready"
            await asyncio.sleep(1)
            assert storage._signer is not None
            signed = storage._signer.sign_headers(
                "PUT", storage._target, "", {}, b"", datetime.now(UTC)
            )


async def test_live_minio_roundtrip_presign_and_errors(endpoint: str) -> None:
    await make_bucket(endpoint)
    storage = S3FileStorage(settings(endpoint, prefix="uploads/"))
    await storage.start()
    try:
        payload = bytes(range(256)) * 1000
        saved = await storage.asave(
            payload, content_type="image/png", filename="a b.png"
        )
        assert await storage.aexists(saved.key)
        assert await storage.aread(saved.key) == payload
        pieces = [p async for p in storage.astream(saved.key)]
        assert b"".join(pieces) == payload
        assert len(pieces) == 4
        with pytest.raises(FileTooLarge):
            await storage.aread(saved.key, max_bytes=10)
        with pytest.raises(StoredFileNotFound):
            await storage.aread("missing/key", max_bytes=10)
        with pytest.raises(StoredFileNotFound):
            _ = [p async for p in storage.astream("missing/key", chunk_bytes=16)]

        empty = await storage.asave(b"", content_type="image/png", filename="empty.png")
        assert await storage.aread(empty.key) == b""
        assert [p async for p in storage.astream(empty.key)] == []
        empty_resp = await storage.open_response(empty.key, disposition="inline")
        assert isinstance(empty_resp, Stream)
        assert empty_resp.length == 0
        assert "image/png" in str(empty_resp.headers)
        assert "inline" in str(empty_resp.headers)
        assert "empty.png" in str(empty_resp.headers)
        assert await storage.adelete(empty.key)

        async with HTTPClient(allow_private_addresses=True) as plain:
            got = await plain.aget(storage.presign_get(saved.key, expires=60).url)
            assert got.body == payload
            put = storage.presign_put(content_type="text/plain", expires=60)
            sent = await plain.aput(put.url, data=b"hello", headers=dict(put.headers))
            assert sent.status == 200
            bad = await plain.aput(
                put.url, data=b"x", headers={"content-type": "text/html"},
                errors={403: None},
            )  # fmt: skip
            assert bad.status == 403
        assert await storage.aread(put.key) == b"hello"

        assert await storage.adelete(saved.key)
        assert not await storage.aexists(saved.key)
        with pytest.raises(StoredFileNotFound):
            await storage.aread(saved.key)
    finally:
        await storage.close()


async def test_live_minio_wrong_credentials_are_denied(endpoint: str) -> None:
    await make_bucket(endpoint)
    storage = S3FileStorage(settings(endpoint, secret="wrong-secret-value"))
    await storage.start()
    try:
        with pytest.raises(StorageAccessDenied):
            await storage.asave(b"data")
        with pytest.raises(StorageAccessDenied):
            await storage.aread("missing/key", max_bytes=10)
    finally:
        await storage.close()


def test_live_minio_standalone_sync_context_manager(endpoint: str) -> None:
    asyncio.run(make_bucket(endpoint))
    with S3FileStorage(settings(endpoint, prefix="sync/")) as storage:
        saved = storage.save(b"sync-minio-bytes", content_type="text/plain")
        assert storage.exists(saved.key)
        assert storage.read(saved.key) == b"sync-minio-bytes"
        assert storage.delete(saved.key)
        assert not storage.exists(saved.key)


async def test_live_minio_multipart_and_streaming(endpoint: str) -> None:
    await make_bucket(endpoint)
    part_size = 5 * 1024 * 1024
    cfg = S3Settings(
        bucket=BUCKET,
        endpoint=endpoint,
        access_key_id=Secret(USER),
        secret_access_key=Secret(PASSWORD),
        timeout=30.0,
        multipart_part_bytes=part_size,
        max_multipart_bytes=20 * 1024 * 1024,
    )
    async with S3FileStorage(cfg) as storage:
        upload = await storage.acreate_multipart_upload(
            "mp/manual.bin", content_type="application/octet-stream"
        )
        p1 = await storage.aupload_part(
            "mp/manual.bin", upload.upload_id, 1, b"a" * part_size
        )
        p2 = await storage.aupload_part("mp/manual.bin", upload.upload_id, 2, b"tail")
        listed = await storage.alist_parts("mp/manual.bin", upload.upload_id)
        assert len(listed.parts) == 2
        done = await storage.acomplete_multipart_upload(
            "mp/manual.bin", upload.upload_id, [p1, p2]
        )
        assert done.etag
        head = await storage.ahead_object("mp/manual.bin")
        assert head.size == part_size + 4
        await storage.adelete("mp/manual.bin")

        aborted = await storage.acreate_multipart_upload("mp/aborted.bin")
        await storage.aabort_multipart_upload("mp/aborted.bin", aborted.upload_id)

        async def stream_chunks() -> AsyncIterator[bytes]:
            yield b"b" * part_size
            yield b"end"

        streamed = await storage.asave_stream(
            stream_chunks(),
            key="mp/streamed.bin",
            content_type="application/octet-stream",
        )
        assert streamed.size == part_size + 3
        await storage.adelete("mp/streamed.bin")


async def test_live_minio_objects_and_presign(endpoint: str) -> None:
    await make_bucket(endpoint)
    async with S3FileStorage(settings(endpoint)) as storage:
        await storage.aput_object(
            "admin/a.txt",
            b"alpha",
            content_type="text/plain",
            cache_control="max-age=60",
            content_disposition="inline",
            metadata={"author": "hinoki"},
            tags={"env": "live"},
            checksum_sha256=True,
        )
        await storage.aput_object("admin/sub/b.txt", b"beta")

        head = await storage.ahead_object("admin/a.txt")
        assert head.size == 5
        assert head.metadata["author"] == "hinoki"
        assert head.cache_control == "max-age=60"

        page = await storage.alist_objects_page(prefix="admin/", delimiter="/")
        assert [o.key for o in page.contents] == ["admin/a.txt"]
        assert page.common_prefixes == ("admin/sub/",)

        all_objs = [o.key async for o in storage.alist_objects(prefix="admin/")]
        assert all_objs == ["admin/a.txt", "admin/sub/b.txt"]

        await storage.acopy_object(
            "admin/a.txt",
            "admin/a-copy.txt",
            metadata_directive="REPLACE",
            metadata={"author": "copied"},
            content_type="text/plain",
        )
        copied_head = await storage.ahead_object("admin/a-copy.txt")
        assert copied_head.metadata["author"] == "copied"

        assert await storage.aget_object_tagging("admin/a.txt") == {"env": "live"}
        await storage.aput_object_tagging("admin/a.txt", {"team": "s3"})
        assert await storage.aget_object_tagging("admin/a.txt") == {"team": "s3"}
        await storage.adelete_object_tagging("admin/a.txt")
        assert await storage.aget_object_tagging("admin/a.txt") == {}

        async with HTTPClient(allow_private_addresses=True) as plain:
            get_override = storage.presign_get(
                "admin/a.txt",
                expires=60,
                response_content_disposition='attachment; filename="custom.txt"',
                response_content_type="text/csv",
            )
            r_get = await plain.aget(get_override.url)
            assert r_get.status == 200
            assert "custom.txt" in r_get.headers.get("content-disposition", "")

            r_head = await plain.arequest(
                "HEAD", storage.presign_head("admin/a.txt", expires=60).url
            )
            assert r_head.status == 200

            post = storage.presign_post(
                "admin/posted.txt",
                expires=60,
                content_type="text/plain",
                min_content_length=1,
                max_content_length=1024,
            )
            boundary = "----HinokiBoundary123"
            form_parts = [
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                ).encode()
                for k, v in post.fields.items()
            ]
            form_parts.append(
                (
                    f"--{boundary}\r\n"
                    'Content-Disposition: form-data; name="file"; filename="p.txt"\r\n'
                    "Content-Type: text/plain\r\n\r\nhello-post\r\n"
                    f"--{boundary}--\r\n"
                ).encode()
            )
            r_post = await plain.apost(
                post.url,
                headers={"content-type": f"multipart/form-data; boundary={boundary}"},
                data=b"".join(form_parts),
            )
            assert r_post.status in {200, 201, 204}
            assert await storage.aread("admin/posted.txt") == b"hello-post"

            r_del = await plain.arequest(
                "DELETE", storage.presign_delete("admin/posted.txt", expires=60).url
            )
            assert r_del.status in {200, 204}

        deleted = await storage.adelete_objects(
            ["admin/a.txt", "admin/a-copy.txt", "admin/sub/b.txt"]
        )
        assert len(deleted.deleted) == 3


async def test_live_minio_bucket_and_versioning_admin(endpoint: str) -> None:
    await make_bucket(endpoint)
    async with S3FileStorage(settings(endpoint)) as storage:
        temp_bucket = f"hinoki-tmp-{uuid.uuid4().hex[:8]}"
        await storage.acreate_bucket(temp_bucket)
        assert await storage.ahead_bucket(temp_bucket)
        assert temp_bucket in [b.name for b in await storage.alist_buckets()]
        await storage.aput_bucket_versioning("Enabled", bucket=temp_bucket)
        assert await storage.aget_bucket_versioning(temp_bucket) == "Enabled"

        temp_storage = S3FileStorage(
            S3Settings(
                bucket=temp_bucket,
                endpoint=endpoint,
                access_key_id=Secret(USER),
                secret_access_key=Secret(PASSWORD),
                timeout=10.0,
            )
        )
        async with temp_storage:
            await temp_storage.aput_object("v/doc.txt", b"v1")
            await temp_storage.aput_object("v/doc.txt", b"v2")
            versions = [
                v async for v in temp_storage.alist_object_versions(prefix="v/")
            ]
            assert len(versions) == 2
            for v in versions:
                assert await temp_storage.adelete_object_version(
                    "v/doc.txt", v.version_id
                )
        await storage.adelete_bucket(temp_bucket)
        assert not await storage.ahead_bucket(temp_bucket)
