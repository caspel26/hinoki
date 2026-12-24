"""Multipart upload and streaming upload tests against an in-memory S3."""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, tzinfo
from io import BytesIO
from typing import Self
from urllib.parse import parse_qs

import pytest

from hinoki.core import ClientTimeoutError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.s3 import CompletedPart, S3FileStorage, S3Settings
from hinoki.s3_types import _parse_xml, _xml_list, _xml_str
from hinoki.storage import FileTooLarge, StorageError, StorageUnavailable

ACCESS = "AKIATESTSYNTHETIC00"
SECRET = "synthetic-secret-access-key-value"
ENDPOINT = "http://127.0.0.1:9000"
PART_SIZE = 5 * 1024 * 1024


class FixedClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls(2026, 12, 14, 12, 0, 0, tzinfo=UTC)


class MultipartFakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.uploads: dict[
            str, tuple[str, dict[str, str], dict[int, tuple[bytes, str]]]
        ] = {}
        self.aborted: list[str] = []
        self.fail_part: int | None = None
        self.next_id = 1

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
        raw_qs = scope.get("query_string")
        qs = parse_qs(
            raw_qs.decode() if isinstance(raw_qs, bytes) else "",
            keep_blank_values=True,
        )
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
        key = path.removeprefix("/photos/")
        if "uploads" in qs or "uploadId" in qs:
            return self._multipart_op(method, key, qs, headers, body)
        if method == "PUT":
            self.objects[key] = (body, dict(headers))
            return 200, {}, b""
        if method == "GET" and key in self.objects:
            data, meta = self.objects[key]
            return 200, {"content-type": meta.get("content-type", "")}, data
        return 404, {}, b""

    def _multipart_op(
        self,
        method: str,
        key: str,
        qs: dict[str, list[str]],
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        if method == "POST" and "uploads" in qs:
            uid = f"upload-{self.next_id}"
            self.next_id += 1
            self.uploads[uid] = (key, dict(headers), {})
            xml = (
                "<InitiateMultipartUploadResult>"
                f"<Bucket>photos</Bucket><Key>{key}</Key><UploadId>{uid}</UploadId>"
                "</InitiateMultipartUploadResult>"
            ).encode()
            return 200, {"content-type": "application/xml"}, xml
        uid = qs["uploadId"][0]
        if method == "PUT" and "partNumber" in qs:
            return self._upload_part(uid, int(qs["partNumber"][0]), headers, body)
        if method == "GET":
            return self._list_parts(key, uid)
        if method == "POST":
            return self._complete_upload(uid, body)
        if method == "DELETE":
            self.uploads.pop(uid, None)
            self.aborted.append(uid)
            return 204, {}, b""
        return 404, {}, b""

    def _complete_upload(
        self, uid: str, body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        up_key, up_headers, parts = self.uploads.pop(uid)
        parsed = _parse_xml(body)
        req_parts = _xml_list(parsed, "Part")
        if not req_parts:
            return 400, {}, b"<Error><Code>MalformedXML</Code></Error>"
        use_sha256 = up_headers.get("x-amz-checksum-algorithm") == "SHA256"
        assembled: list[bytes] = []
        for idx, item in enumerate(req_parts):
            num = int(_xml_str(item, "PartNumber"))
            etag = _xml_str(item, "ETag")
            data, stored_etag = parts[num]
            if etag != stored_etag:
                return 400, {}, b"<Error><Code>InvalidPart</Code></Error>"
            if use_sha256 and not _xml_str(item, "ChecksumSHA256"):
                return 400, {}, b"<Error><Code>InvalidRequest</Code></Error>"
            if idx < len(req_parts) - 1 and len(data) < PART_SIZE:
                return 400, {}, b"<Error><Code>EntityTooSmall</Code></Error>"
            assembled.append(data)
        joined = b"".join(assembled)
        etag = f'"{hashlib.sha256(joined).hexdigest()[:16]}-{len(req_parts)}"'
        self.objects[up_key] = (joined, up_headers)
        xml = (
            f"<CompleteMultipartUploadResult><Key>{up_key}</Key>"
            f"<ETag>{etag}</ETag></CompleteMultipartUploadResult>"
        ).encode()
        return 200, {"content-type": "application/xml"}, xml

    def _upload_part(
        self, uid: str, part_num: int, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if self.fail_part == part_num:
            return 500, {}, b"<Error><Code>InternalError</Code></Error>"
        _, _, parts = self.uploads[uid]
        etag = f'"{hashlib.sha256(body).hexdigest()[:16]}"'
        parts[part_num] = (body, etag)
        out = {"etag": etag}
        if "x-amz-checksum-sha256" in headers:
            out["x-amz-checksum-sha256"] = headers["x-amz-checksum-sha256"]
        return 200, out, b""

    def _list_parts(self, key: str, uid: str) -> tuple[int, dict[str, str], bytes]:
        _, _, parts = self.uploads[uid]
        items = "".join(
            f"<Part><PartNumber>{num}</PartNumber><ETag>{etag}</ETag>"
            f"<Size>{len(data)}</Size></Part>"
            for num, (data, etag) in sorted(parts.items())
        )
        xml = (
            f"<ListPartsResult><Bucket>photos</Bucket><Key>{key}</Key>"
            f"<UploadId>{uid}</UploadId><IsTruncated>false</IsTruncated>"
            f"{items}</ListPartsResult>"
        ).encode()
        return 200, {"content-type": "application/xml"}, xml


def make_storage(
    fake: MultipartFakeS3,
    *,
    part_bytes: int = PART_SIZE,
    threshold_bytes: int = 8 * 1024 * 1024,
    max_multipart_bytes: int = 20 * 1024 * 1024,
    concurrency: int = 2,
) -> S3FileStorage:
    return S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            multipart_part_bytes=part_bytes,
            multipart_threshold_bytes=threshold_bytes,
            max_multipart_bytes=max_multipart_bytes,
            multipart_concurrency=concurrency,
            retries=1,
        ),
        client=HTTPClient.fake(app=fake),
        clock=FixedClock,
    )


async def test_low_level_multipart_lifecycle() -> None:
    fake = MultipartFakeS3()
    storage = make_storage(fake)

    upload = await storage.acreate_multipart_upload(
        "ab/cd", content_type="application/octet-stream", filename="big.bin"
    )
    p1 = await storage.aupload_part("ab/cd", upload.upload_id, 1, b"h" * PART_SIZE)
    p2 = await storage.aupload_part("ab/cd", upload.upload_id, 2, b"world!")
    listed = await storage.alist_parts("ab/cd", upload.upload_id)
    assert len(listed.parts) == 2
    assert listed.parts[0].part_number == 1
    assert listed.parts[0].size == PART_SIZE
    assert not listed.is_truncated

    completed = await storage.acomplete_multipart_upload(
        "ab/cd", upload.upload_id, [p1, p2]
    )
    assert completed.key == "ab/cd"
    assert fake.objects["ab/cd"][0] == (b"h" * PART_SIZE) + b"world!"

    upload2 = await storage.acreate_multipart_upload("ab/ef")
    await storage.aabort_multipart_upload("ab/ef", upload2.upload_id)
    assert upload2.upload_id in fake.aborted


async def test_streaming_multipart_upload_async_and_abort_on_failure() -> None:
    fake = MultipartFakeS3()
    storage = make_storage(
        fake, part_bytes=PART_SIZE, max_multipart_bytes=15 * 1024 * 1024
    )
    payload = b"x" * (PART_SIZE * 2 + 123)

    async def chunks() -> AsyncIterator[bytes]:
        for offset in range(0, len(payload), 1024 * 1024):
            yield payload[offset : offset + 1024 * 1024]

    saved = await storage.asave_stream(
        chunks(), content_type="application/octet-stream", filename="stream.bin"
    )
    assert saved.size == len(payload)
    assert saved.sha256 == hashlib.sha256(payload).hexdigest()
    assert fake.objects[saved.key][0] == payload

    # Empty stream falls back to single PUT
    async def empty_chunks() -> AsyncIterator[bytes]:
        if False:
            yield b""

    empty_saved = await storage.asave_stream(empty_chunks(), content_type="text/plain")
    assert empty_saved.size == 0
    assert fake.objects[empty_saved.key][0] == b""

    # Exceeding max_bytes aborts the multipart upload
    async def too_big() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield b"z" * PART_SIZE

    with pytest.raises(FileTooLarge):
        await storage.asave_stream(too_big(), max_bytes=PART_SIZE + 100)
    assert len(fake.aborted) >= 1

    # Part upload failure aborts the multipart upload
    fake.fail_part = 2
    with pytest.raises(StorageError):
        await storage.asave_stream(chunks())
    assert len(fake.aborted) >= 2


def test_streaming_multipart_upload_sync_and_asave_threshold() -> None:
    fake = MultipartFakeS3()
    storage = make_storage(fake, part_bytes=PART_SIZE, threshold_bytes=6 * 1024 * 1024)
    payload = b"y" * (PART_SIZE + 50)

    def sync_chunks() -> Iterator[bytes]:
        yield payload[: 3 * 1024 * 1024]
        yield payload[3 * 1024 * 1024 :]

    with storage:
        saved = storage.save_stream(sync_chunks(), content_type="text/plain")
        assert saved.size == len(payload)
        assert fake.objects[saved.key][0] == payload

        from_file = storage.save_stream(BytesIO(b"file-like-data"))
        assert fake.objects[from_file.key][0] == b"file-like-data"

        # save() above threshold uses multipart automatically
        big_payload = b"m" * (7 * 1024 * 1024)
        big = storage.save(big_payload, content_type="application/octet-stream")
        assert big.size == len(big_payload)
        assert fake.objects[big.key][0] == big_payload


async def test_asave_aborts_multipart_upload_on_first_flush_part_failure() -> None:
    fake = MultipartFakeS3()
    fake.fail_part = 2
    storage = make_storage(
        fake,
        part_bytes=PART_SIZE,
        threshold_bytes=PART_SIZE,
        max_multipart_bytes=PART_SIZE * 4,
        concurrency=2,
    )
    with pytest.raises(StorageUnavailable):
        await storage.asave(b"x" * (PART_SIZE * 3), content_type="text/plain")
    assert fake.uploads == {}
    assert len(fake.aborted) == 1


class _SlowMultipartFakeS3(MultipartFakeS3):
    async def __call__(
        self,
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        await asyncio.sleep(0.05)
        await super().__call__(scope, receive, send)


def _run_stream_in_thread(
    storage: S3FileStorage,
    chunks: int,
    *,
    max_bytes: int | None = None,
) -> tuple[bool, list[BaseException]]:
    errors: list[BaseException] = []

    def target() -> None:
        try:
            storage.save_stream(
                (b"z" * (1024 * 1024) for _ in range(chunks)),
                max_bytes=max_bytes,
            )
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(5.0)
    return thread.is_alive(), errors


def test_save_stream_threaded_does_not_block_on_early_failure() -> None:
    oversize_fake = _SlowMultipartFakeS3()
    oversize_storage = make_storage(oversize_fake, max_multipart_bytes=40 * 1024 * 1024)
    with oversize_storage:
        alive, errors = _run_stream_in_thread(
            oversize_storage, 30, max_bytes=PART_SIZE * 2 + 100
        )
    assert not alive
    assert len(errors) == 1
    assert isinstance(errors[0], FileTooLarge)
    assert oversize_fake.uploads == {}

    failing_fake = _SlowMultipartFakeS3()
    failing_fake.fail_part = 1
    failing_storage = make_storage(failing_fake, max_multipart_bytes=40 * 1024 * 1024)
    with failing_storage:
        alive, errors = _run_stream_in_thread(failing_storage, 30)
    assert not alive
    assert len(errors) == 1
    assert isinstance(errors[0], StorageUnavailable)
    assert failing_fake.uploads == {}
    assert len(failing_fake.aborted) == 1


async def test_complete_multipart_upload_is_not_retried_blindly() -> None:
    calls: list[tuple[str, str]] = []

    async def timeout_on_complete(
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        while (await receive()).get("more_body"):
            pass
        method = str(scope["method"])
        raw_qs = scope.get("query_string", b"")
        qs = raw_qs.decode() if isinstance(raw_qs, bytes) else ""
        calls.append((method, qs))
        if len(calls) == 1:
            raise ClientTimeoutError("lost response after completion")
        await send(
            {
                "type": "http.response.start",
                "status": 404,
                "headers": [(b"content-type", b"application/xml")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"<Error><Code>NoSuchUpload</Code></Error>",
            }
        )

    storage = S3FileStorage(
        S3Settings(
            bucket="photos",
            endpoint=ENDPOINT,
            access_key_id=Secret(ACCESS),
            secret_access_key=Secret(SECRET),
            retries=3,
        ),
        client=HTTPClient.fake(app=timeout_on_complete),
        clock=FixedClock,
    )
    with pytest.raises(StorageUnavailable):
        await storage.acomplete_multipart_upload(
            "ab/cd", "u1", [CompletedPart(1, '"etag1"')]
        )
    assert len(calls) == 1
