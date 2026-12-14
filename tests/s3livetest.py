"""S3 storage against a disposable MinIO in Docker on a free loopback port.

Skipped when Docker or the image is unavailable. Only synthetic data; the
container is removed at the end and no other container or port is touched.
"""

import asyncio
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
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
    signed = storage._signer.sign_headers(
        "PUT", storage._target, "", {}, b"", datetime.now(UTC)
    )
    async with HTTPClient() as client:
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

        async with HTTPClient() as plain:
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
