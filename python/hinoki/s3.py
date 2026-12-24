"""S3-compatible file storage (AWS S3, MinIO) with an own SigV4 signer.

    class Config(AppSettings):
        s3: S3Settings

    storage = S3FileStorage(config.s3)
    app = Hinoki(modules=[FileStorageModule(storage)])

See ``docs/storage-s3.md`` and ADR 0013. Constructing the storage performs no
I/O; the one ``HTTPClient`` is opened by ``start()`` in the worker's lifespan.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
from collections.abc import AsyncIterator, Coroutine, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import BinaryIO, Literal, Self, TypedDict, Unpack
from urllib.parse import unquote

from hinoki import context, core
from hinoki.blocking import refuse_event_loop, run_sync
from hinoki.http.clients import ClientResponse, HTTPClient, Retry, Timeouts
from hinoki.http.response import Response
from hinoki.http.stream import Stream
from hinoki.parsers import UploadedFile
from hinoki.s3_credentials import (
    AssumeRoleCredentialProvider,
    ContainerCredentialProvider,
    CredentialProvider,
    Credentials,
    DefaultCredentialChain,
    EnvCredentialProvider,
    IMDSv2CredentialProvider,
    ProfileCredentialProvider,
    StaticCredentialProvider,
    WebIdentityCredentialProvider,
)
from hinoki.s3_helpers import (
    STATUS_NOT_FOUND,
    STATUS_RANGE,
    _check_s3_key,
    _check_xml_error_body,
    _Chunk,
    _complete_multipart_xml,
    _content_md5,
    _copy_headers,
    _create_bucket_xml,
    _delete_objects_xml,
    _LoopThread,
    _parse_buckets,
    _parse_copy_result,
    _parse_delete_result,
    _parse_head_object,
    _parse_list_objects,
    _parse_list_parts,
    _parse_list_versions,
    _parse_tagging,
    _presign_post_parts,
    _put_headers,
    _raise_for_status,
    _sha256_b64,
    _tagging_xml,
    _total_size,
    _valid_rest_chunk,
    _validate_field_casing,
    _validate_tags,
    _verify_checksum_header,
    _versioning_xml,
)
from hinoki.s3_retry import RetryPolicy, run_with_retry
from hinoki.s3_signing import (
    _build_target,
    _PostPolicy,
    _service_target,
    _Signer,
    _Target,
)
from hinoki.s3_types import (
    MAX_PART_BYTES,
    MIN_CHUNK_BYTES,
    MIN_PART_BYTES,
    BucketInfo,
    CompletedMultipartUpload,
    CompletedPart,
    CopyOptions,
    CopyResult,
    DeletedObject,
    DeleteError,
    DeleteResult,
    ListObjectsPage,
    ListPartsPage,
    ListVersionsPage,
    MultipartUpload,
    ObjectMetadata,
    ObjectSummary,
    ObjectVersion,
    PartInfo,
    PresignedPost,
    PresignedURL,
    PresignPostOptions,
    PutOptions,
    S3Settings,
    _check_bucket,
    _check_region,
    _parse_xml,
    _validate_header_value,
    _xml_str,
)
from hinoki.storage import (
    FileStorage,
    FileTooLarge,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
    StoredFile,
    _download_headers,
    _file_parts,
    _max_size,
    _new_key,
    _response_media,
    _whole,
)

MAX_DELETE_BATCH = 1000
MAX_PART_NUMBER = 10000
STREAM_READ_BYTES = 64 * 1024
CONTROL_PLANE_MAX_BYTES = 8 * 1024 * 1024
MAX_LIST_PAGES = 10000


class _SendOptions(TypedDict, total=False):
    body: bytes
    headers: Mapping[str, str] | None
    query: Sequence[tuple[str, str]]
    limit: int | None
    idempotent: bool
    too_large_is_unavailable: bool
    signing_region: str | None


@dataclass(frozen=True, slots=True)
class _StreamTarget:
    key: str
    media: str
    filename: str
    limit: int
    part_size: int
    workers: int
    options: PutOptions


@dataclass(slots=True)
class _StreamState:
    upload_id: str
    part_num: int
    in_flight: set[asyncio.Task[CompletedPart]]
    completed_parts: list[CompletedPart]
    total: int
    digest: str


def _target(settings: S3Settings) -> _Target:
    return _build_target(
        bucket=settings.bucket,
        region=settings.region,
        endpoint=settings.endpoint,
        path_style=settings.path_style,
        dualstack=settings.dualstack,
    )


def _build_provider(
    settings: S3Settings,
    clock: type[datetime],
) -> CredentialProvider:
    static: StaticCredentialProvider | None = None
    if settings.access_key_id is not None and settings.secret_access_key is not None:
        static = StaticCredentialProvider(
            settings.access_key_id,
            settings.secret_access_key,
            settings.session_token,
        )
        if not settings.role_arn:
            return static
    return DefaultCredentialChain(
        static=static,
        profile=settings.profile,
        role_arn=settings.role_arn,
        role_session_name=settings.role_session_name,
        external_id=settings.external_id,
        sts_endpoint=settings.sts_endpoint,
        region=settings.region,
        use_imds=settings.use_imds,
        imds_endpoint=settings.imds_endpoint,
        allow_insecure=settings.allow_insecure,
        clock=clock,
    )


async def _iter_async_source(
    source: AsyncIterator[bytes] | BinaryIO,
) -> AsyncIterator[bytes]:
    if isinstance(source, AsyncIterator):
        async for chunk in source:
            if chunk:
                yield bytes(chunk)
        return
    while True:
        chunk = await asyncio.to_thread(source.read, STREAM_READ_BYTES)
        if not chunk:
            break
        yield bytes(chunk)


def _iter_sync_source(source: Iterator[bytes] | BinaryIO) -> Iterator[bytes]:
    if isinstance(source, Iterator) and not hasattr(source, "read"):
        for chunk in source:
            if chunk:
                yield bytes(chunk)
        return
    while True:
        chunk = source.read(STREAM_READ_BYTES)
        if not chunk:
            break
        yield bytes(chunk)


async def _async_from_sync(
    items: Iterator[bytes] | BinaryIO,
) -> AsyncIterator[bytes]:
    for chunk in _iter_sync_source(items):
        yield chunk


async def _iter_queue(queue: asyncio.Queue[bytes | None]) -> AsyncIterator[bytes]:
    while True:
        chunk = await queue.get()
        if chunk is None:
            return
        yield chunk


class S3FileStorage(FileStorage):
    """``FileStorage`` over an S3-compatible bucket with SigV4, multipart and admin."""

    def __init__(
        self,
        settings: S3Settings,
        *,
        client: HTTPClient | None = None,
        clock: type[datetime] = datetime,
        credential_provider: CredentialProvider | None = None,
    ) -> None:
        self.settings = settings
        self.max_file_bytes = settings.max_file_bytes
        self._clock = clock
        self._provider = (
            credential_provider
            if credential_provider is not None
            else _build_provider(settings, clock)
        )
        self._target = _target(settings)
        self._service = _service_target(
            region=settings.region,
            endpoint=settings.endpoint,
            dualstack=settings.dualstack,
        )
        self._retry = RetryPolicy(
            max_attempts=settings.retries,
            base_delay=settings.retry_base_delay,
            max_delay=settings.retry_max_delay,
            total_deadline=settings.retry_deadline,
        )
        self._signer: _Signer | None = (
            _Signer(
                settings.access_key_id,
                settings.secret_access_key,
                settings.region,
                settings.session_token,
            )
            if settings.access_key_id is not None
            and settings.secret_access_key is not None
            else None
        )
        self._client = client
        self._owns_client = client is None
        self._loop_thread: _LoopThread | None = None

    def __repr__(self) -> str:
        return f"S3FileStorage(bucket={self.settings.bucket!r})"

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def __enter__(self) -> Self:
        refuse_event_loop()
        if self._loop_thread is not None:
            raise RuntimeError("storage sync context is already open")
        loop_thread = _LoopThread(self.settings.timeout)
        loop_thread.start()
        try:
            loop_thread.run(self.start())
        except BaseException:
            loop_thread.stop()
            raise
        self._loop_thread = loop_thread
        return self

    def __exit__(self, *_: object) -> None:
        loop_thread, self._loop_thread = self._loop_thread, None
        if loop_thread is not None:
            try:
                loop_thread.run(self.close())
            finally:
                loop_thread.stop()

    async def start(self) -> None:
        if self._client is not None:
            return
        settings = self.settings
        self._client = HTTPClient(
            timeouts=Timeouts(
                settings.connect_timeout, settings.timeout, settings.timeout
            ),
            retry=Retry(attempts=1),
            max_per_origin=settings.max_connections,
            max_response_bytes=settings.chunk_bytes + MIN_CHUNK_BYTES,
            allow_private_addresses=True,
        )
        self._owns_client = True

    async def close(self) -> None:
        if not self._owns_client:
            return
        client, self._client = self._client, None
        self._owns_client = False
        if client is not None:
            await client.aclose()

    def _run_blocking[T](self, coroutine: Coroutine[object, None, T]) -> T:
        try:
            refuse_event_loop(coroutine)
        except RuntimeError:
            coroutine.close()
            raise
        if context.event_loop.get() is not None:
            return run_sync(coroutine)
        if self._loop_thread is not None:
            return self._loop_thread.run(coroutine)
        if self._client is None:
            coroutine.close()
            raise StorageUnavailable("storage module is not started")
        return asyncio.run(coroutine)

    def _now(self) -> datetime:
        return self._clock.now(UTC)

    def _name(self, key: str) -> str:
        _check_s3_key(key)
        return f"{self.settings.prefix}{key}"

    def _signer_from(self, creds: Credentials, *, region: str | None = None) -> _Signer:
        return _Signer(
            creds.access_key_id,
            creds.secret_access_key,
            self.settings.region if region is None else region,
            creds.session_token,
        )

    async def _send(
        self,
        method: str,
        target: _Target,
        name: str,
        **opts: Unpack[_SendOptions],
    ) -> ClientResponse:
        client = self._client
        if client is None:
            raise StorageUnavailable("storage module is not started")
        body = opts.get("body", b"")
        headers = opts.get("headers")
        query = opts.get("query", ())
        limit = opts.get("limit")
        idempotent = opts.get("idempotent", False)
        too_large_is_unavailable = opts.get("too_large_is_unavailable", True)
        signing_region = opts.get("signing_region")
        transport_limit = max(limit, MIN_CHUNK_BYTES) if limit is not None else None
        url = target.url(name, query)

        async def attempt() -> ClientResponse:
            creds = await self._provider.aresolve(client)
            signer = self._signer_from(creds, region=signing_region)
            self._signer = signer
            signed = signer.sign_headers(
                method, target, name, headers or {}, body, self._now(), query=query
            )
            return await client.arequest(
                method,
                url,
                headers=signed,
                data=body or None,
                max_response_bytes=transport_limit,
            )

        return await run_with_retry(
            self._retry,
            method,
            attempt,
            idempotent=idempotent,
            too_large_is_unavailable=too_large_is_unavailable,
        )

    async def _call(
        self,
        method: str,
        key: str,
        **opts: Unpack[_SendOptions],
    ) -> ClientResponse:
        return await self._send(method, self._target, self._name(key), **opts)

    def _bucket_target(
        self, bucket: str | None, *, region: str | None = None
    ) -> _Target:
        target_bucket = (
            self.settings.bucket if bucket is None else _check_bucket(bucket)
        )
        effective_region = self.settings.region if region is None else region
        if (
            target_bucket == self.settings.bucket
            and effective_region == self.settings.region
        ):
            return self._target
        return _build_target(
            bucket=target_bucket,
            region=effective_region,
            endpoint=self.settings.endpoint,
            path_style=self.settings.path_style,
            dualstack=self.settings.dualstack,
        )

    # ---- Core FileStorage API ----

    async def aput_object(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        limit = _max_size(max_bytes, self.max_file_bytes)
        if len(data) > limit:
            raise FileTooLarge
        media = core.normalize_content_type(content_type or "application/octet-stream")
        shown = filename or ""
        headers, checksum = _put_headers(media, shown, options, data)
        reply = await self._call("PUT", key, body=data, headers=headers)
        _raise_for_status(reply.status)
        if checksum is not None:
            _verify_checksum_header(reply.headers, checksum)
        digest = hashlib.sha256(data).hexdigest()
        return StoredFile(key, len(data), media, digest, shown)

    def put_object(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        return self._run_blocking(
            self.aput_object(
                key,
                data,
                content_type=content_type,
                filename=filename,
                max_bytes=max_bytes,
                **options,
            )
        )

    async def asave(
        self,
        file: UploadedFile | bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        content, media, name = _file_parts(file, content_type, filename)
        if (
            len(content) > self.settings.multipart_threshold_bytes
            and len(content) > self.settings.multipart_part_bytes
        ):
            limit = _max_size(max_bytes, self.settings.max_multipart_bytes)
            if len(content) > limit:
                raise FileTooLarge
            return await self.asave_stream(
                _async_from_sync(iter((content,))),
                content_type=media,
                filename=name,
                max_bytes=limit,
                **options,
            )
        limit = _max_size(max_bytes, self.max_file_bytes)
        if len(content) > limit:
            raise FileTooLarge
        return await self.aput_object(
            _new_key(),
            content,
            content_type=media,
            filename=name,
            max_bytes=limit,
            **options,
        )

    def save(
        self,
        file: UploadedFile | bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        return self._run_blocking(
            self.asave(
                file,
                content_type=content_type,
                filename=filename,
                max_bytes=max_bytes,
                **options,
            )
        )

    async def aread(self, key: str, *, max_bytes: int | None = None) -> bytes:
        limit = _max_size(max_bytes, self.max_file_bytes)
        reply = await self._call(
            "GET",
            key,
            headers={"range": f"bytes=0-{limit}"},
            limit=limit + 1,
            too_large_is_unavailable=False,
        )
        if reply.status == STATUS_RANGE:
            return b""
        _raise_for_status(reply.status)
        if len(reply.body) > limit:
            raise FileTooLarge
        return reply.body

    def read(self, key: str, *, max_bytes: int | None = None) -> bytes:
        return self._run_blocking(self.aread(key, max_bytes=max_bytes))

    async def aexists(self, key: str) -> bool:
        reply = await self._call("HEAD", key)
        if reply.status == STATUS_NOT_FOUND:
            return False
        _raise_for_status(reply.status)
        return True

    def exists(self, key: str) -> bool:
        return self._run_blocking(self.aexists(key))

    async def adelete(self, key: str) -> bool:
        if not await self.aexists(key):
            return False
        _raise_for_status((await self._call("DELETE", key)).status)
        return True

    def delete(self, key: str) -> bool:
        return self._run_blocking(self.adelete(key))

    async def adelete_object(self, key: str) -> None:
        """Send a single ``DELETE`` request for ``key`` without a prior ``HEAD``."""
        _raise_for_status((await self._call("DELETE", key)).status)

    def delete_object(self, key: str) -> None:
        """Send a single ``DELETE`` request for ``key`` without a prior ``HEAD``."""
        self._run_blocking(self.adelete_object(key))

    async def _first_chunk(self, key: str, limit: int, chunk: int) -> _Chunk:
        reply = await self._call(
            "GET", key, headers={"range": f"bytes=0-{chunk - 1}"}, limit=chunk
        )
        if reply.status == STATUS_RANGE:
            head = await self._call("HEAD", key)
            _raise_for_status(head.status)
            return _Chunk(b"", 0, head.headers.get("etag", ""), head.headers)
        _raise_for_status(reply.status)
        total = _total_size(reply)
        if total > limit:
            raise FileTooLarge
        return _Chunk(reply.body, total, reply.headers.get("etag", ""), reply.headers)

    async def _rest(self, key: str, first: _Chunk, chunk: int) -> AsyncIterator[bytes]:
        if first.body:
            yield first.body
        offset = len(first.body)
        while offset < first.total:
            headers = {"range": f"bytes={offset}-{offset + chunk - 1}"}
            if first.etag:
                headers["if-match"] = first.etag
            reply = await self._call("GET", key, headers=headers, limit=chunk)
            _raise_for_status(reply.status)
            if not _valid_rest_chunk(reply, offset, chunk, first.total):
                raise StorageUnavailable
            offset += len(reply.body)
            yield reply.body

    async def astream(
        self,
        key: str,
        *,
        chunk_bytes: int | None = None,
        max_bytes: int | None = None,
    ) -> AsyncIterator[bytes]:
        limit = _max_size(max_bytes, self.settings.max_multipart_bytes)
        chunk = self._chunk(chunk_bytes)
        first = await self._first_chunk(key, limit, chunk)
        async for piece in self._rest(key, first, chunk):
            yield piece

    def _chunk(self, value: int | None) -> int:
        if value is None:
            return self.settings.chunk_bytes
        _whole(value, "chunk_bytes", 1)
        return min(value, self.settings.chunk_bytes)

    async def open_response(
        self,
        key: str,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        disposition: Literal["attachment", "inline"] = "attachment",
        max_bytes: int | None = None,
    ) -> Response:
        chunk = self.settings.chunk_bytes
        limit = _max_size(max_bytes, self.settings.max_multipart_bytes)
        first = await self._first_chunk(key, limit, chunk)
        shown = filename or unquote(first.headers.get("x-amz-meta-filename", ""))
        stored = core.normalize_content_type(
            first.headers.get("content-type", "application/octet-stream")
        )
        media = _response_media(content_type, stored, shown)
        return Stream(
            self._rest(key, first, chunk),
            content_type=media,
            headers=_download_headers(disposition, shown, media),
            length=first.total,
        )

    # ---- Multipart Upload & Streaming Upload ----

    async def acreate_multipart_upload(
        self,
        key: str,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        **options: Unpack[PutOptions],
    ) -> MultipartUpload:
        media = core.normalize_content_type(content_type or "application/octet-stream")
        headers, _ = _put_headers(media, filename or "", options)
        if options.get("checksum_sha256", True):
            headers["x-amz-checksum-algorithm"] = "SHA256"
        reply = await self._call(
            "POST",
            key,
            headers=headers,
            query=(("uploads", ""),),
            limit=CONTROL_PLANE_MAX_BYTES,
        )
        _raise_for_status(reply.status)
        _check_xml_error_body(reply.body)
        upload_id = _xml_str(_parse_xml(reply.body), "UploadId")
        if not upload_id:
            raise StorageError
        return MultipartUpload(key=key, upload_id=upload_id)

    def create_multipart_upload(
        self,
        key: str,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        **options: Unpack[PutOptions],
    ) -> MultipartUpload:
        return self._run_blocking(
            self.acreate_multipart_upload(
                key, content_type=content_type, filename=filename, **options
            )
        )

    async def aupload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        data: bytes,
        *,
        checksum_sha256: bool = True,
    ) -> CompletedPart:
        _whole(part_number, "part_number", 1)
        if part_number > MAX_PART_NUMBER:
            raise ValueError(f"part_number must be at most {MAX_PART_NUMBER}")
        headers: dict[str, str] = {}
        expected_b64: str | None = None
        if checksum_sha256:
            expected_b64 = _sha256_b64(data)
            headers["x-amz-checksum-sha256"] = expected_b64
        reply = await self._call(
            "PUT",
            key,
            body=data,
            headers=headers,
            query=(("partNumber", str(part_number)), ("uploadId", upload_id)),
        )
        _raise_for_status(reply.status)
        if expected_b64 is not None:
            _verify_checksum_header(reply.headers, expected_b64)
        etag = reply.headers.get("etag", "")
        return CompletedPart(part_number, etag, expected_b64)

    def upload_part(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        data: bytes,
        *,
        checksum_sha256: bool = True,
    ) -> CompletedPart:
        return self._run_blocking(
            self.aupload_part(
                key, upload_id, part_number, data, checksum_sha256=checksum_sha256
            )
        )

    async def acomplete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        parts: Sequence[CompletedPart],
    ) -> CompletedMultipartUpload:
        if not parts:
            raise ValueError("parts must not be empty")
        body = _complete_multipart_xml(parts)
        reply = await self._call(
            "POST",
            key,
            body=body,
            headers={"content-type": "application/xml"},
            query=(("uploadId", upload_id),),
            limit=CONTROL_PLANE_MAX_BYTES,
        )
        _raise_for_status(reply.status)
        _check_xml_error_body(reply.body)
        parsed = _parse_xml(reply.body)
        etag = _xml_str(parsed, "ETag")
        if not etag:
            raise StorageError
        return CompletedMultipartUpload(
            key=key,
            etag=etag,
            version_id=reply.headers.get("x-amz-version-id"),
            checksum_sha256=reply.headers.get("x-amz-checksum-sha256"),
        )

    def complete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        parts: Sequence[CompletedPart],
    ) -> CompletedMultipartUpload:
        return self._run_blocking(
            self.acomplete_multipart_upload(key, upload_id, parts)
        )

    async def aabort_multipart_upload(self, key: str, upload_id: str) -> None:
        reply = await self._call("DELETE", key, query=(("uploadId", upload_id),))
        _raise_for_status(reply.status)

    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        self._run_blocking(self.aabort_multipart_upload(key, upload_id))

    async def alist_parts(
        self,
        key: str,
        upload_id: str,
        *,
        max_parts: int = 1000,
        part_number_marker: int | None = None,
    ) -> ListPartsPage:
        _whole(max_parts, "max_parts", 1)
        query: list[tuple[str, str]] = [
            ("uploadId", upload_id),
            ("max-parts", str(min(max_parts, 1000))),
        ]
        if part_number_marker is not None:
            query.append(("part-number-marker", str(part_number_marker)))
        reply = await self._call("GET", key, query=query, limit=CONTROL_PLANE_MAX_BYTES)
        _raise_for_status(reply.status)
        return _parse_list_parts(reply.body, key, upload_id)

    def list_parts(
        self,
        key: str,
        upload_id: str,
        *,
        max_parts: int = 1000,
        part_number_marker: int | None = None,
    ) -> ListPartsPage:
        return self._run_blocking(
            self.alist_parts(
                key,
                upload_id,
                max_parts=max_parts,
                part_number_marker=part_number_marker,
            )
        )

    async def asave_stream(
        self,
        source: AsyncIterator[bytes] | BinaryIO,
        *,
        key: str | None = None,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        part_bytes: int | None = None,
        concurrency: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        target_key = _new_key() if key is None else key
        _check_s3_key(target_key)
        limit = _max_size(max_bytes, self.settings.max_multipart_bytes)
        part_size = self._part_size(part_bytes)
        workers = self._concurrency(concurrency)
        media = core.normalize_content_type(content_type or "application/octet-stream")
        shown = filename or ""
        return await self._stream_multipart(
            _iter_async_source(source),
            _StreamTarget(
                key=target_key,
                media=media,
                filename=shown,
                limit=limit,
                part_size=part_size,
                workers=workers,
                options=options,
            ),
        )

    def save_stream(
        self,
        source: Iterator[bytes] | BinaryIO,
        *,
        key: str | None = None,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
        part_bytes: int | None = None,
        concurrency: int | None = None,
        **options: Unpack[PutOptions],
    ) -> StoredFile:
        refuse_event_loop()
        loop = context.event_loop.get()
        if loop is None and self._loop_thread is not None:
            loop = self._loop_thread.loop
        if loop is None:
            return self._run_blocking(
                self.asave_stream(
                    _async_from_sync(source),
                    key=key,
                    content_type=content_type,
                    filename=filename,
                    max_bytes=max_bytes,
                    part_bytes=part_bytes,
                    concurrency=concurrency,
                    **options,
                )
            )
        spec = _StreamTarget(
            key=_new_key() if key is None else key,
            media=core.normalize_content_type(
                content_type or "application/octet-stream"
            ),
            filename=filename or "",
            limit=_max_size(max_bytes, self.settings.max_multipart_bytes),
            part_size=self._part_size(part_bytes),
            workers=self._concurrency(concurrency),
            options=options,
        )
        _check_s3_key(spec.key)
        return self._save_stream_threaded(loop, source, spec)

    def _save_stream_threaded(
        self,
        loop: asyncio.AbstractEventLoop,
        source: Iterator[bytes] | BinaryIO,
        spec: _StreamTarget,
    ) -> StoredFile:
        queue, done = asyncio.run_coroutine_threadsafe(
            self._make_stream_sync(), loop
        ).result()
        task_future = asyncio.run_coroutine_threadsafe(
            self._run_stream_queue(queue, done, spec),
            loop,
        )
        try:
            for chunk in _iter_sync_source(source):
                pushed = asyncio.run_coroutine_threadsafe(
                    self._put_unless_done(queue, done, chunk), loop
                ).result()
                if not pushed:
                    break
            else:
                asyncio.run_coroutine_threadsafe(
                    self._put_unless_done(queue, done, None), loop
                ).result()
            return task_future.result()
        except BaseException:
            task_future.cancel()
            concurrent.futures.wait((task_future,))
            raise

    @staticmethod
    async def _make_stream_sync() -> tuple[asyncio.Queue[bytes | None], asyncio.Event]:
        return asyncio.Queue(maxsize=2), asyncio.Event()

    async def _run_stream_queue(
        self,
        queue: asyncio.Queue[bytes | None],
        done: asyncio.Event,
        spec: _StreamTarget,
    ) -> StoredFile:
        try:
            return await self._stream_multipart(_iter_queue(queue), spec)
        finally:
            done.set()

    @staticmethod
    async def _put_unless_done(
        queue: asyncio.Queue[bytes | None],
        done: asyncio.Event,
        item: bytes | None,
    ) -> bool:
        if done.is_set():
            return False
        put_task = asyncio.create_task(queue.put(item))
        done_task = asyncio.create_task(done.wait())
        finished, pending = await asyncio.wait(
            (put_task, done_task), return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if put_task in finished and not put_task.cancelled():
            put_task.result()
            return True
        return False

    def _part_size(self, value: int | None) -> int:
        if value is None:
            return self.settings.multipart_part_bytes
        _whole(value, "part_bytes", MIN_PART_BYTES)
        return min(value, MAX_PART_BYTES)

    def _concurrency(self, value: int | None) -> int:
        if value is None:
            return self.settings.multipart_concurrency
        _whole(value, "concurrency", 1)
        return min(value, 16)

    async def _abort_quietly(
        self,
        tasks: set[asyncio.Task[CompletedPart]] | list[asyncio.Task[CompletedPart]],
        target_key: str,
        upload_id: str | None,
    ) -> None:
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if upload_id is not None:
            with suppress(Exception):
                await self.aabort_multipart_upload(target_key, upload_id)

    async def _finish_stream_multipart(
        self,
        spec: _StreamTarget,
        state: _StreamState,
        buf: bytearray,
    ) -> StoredFile:
        use_checksum = bool(spec.options.get("checksum_sha256", True))
        if buf:
            state.part_num += 1
            if state.part_num > MAX_PART_NUMBER:
                raise FileTooLarge
            state.in_flight.add(
                asyncio.create_task(
                    self.aupload_part(
                        spec.key,
                        state.upload_id,
                        state.part_num,
                        bytes(buf),
                        checksum_sha256=use_checksum,
                    )
                )
            )
        if state.in_flight:
            state.completed_parts.extend(await asyncio.gather(*state.in_flight))
            state.in_flight.clear()
        await self.acomplete_multipart_upload(
            spec.key, state.upload_id, state.completed_parts
        )
        return StoredFile(
            spec.key, state.total, spec.media, state.digest, spec.filename
        )

    @staticmethod
    def _collect_completed_parts(
        done: set[asyncio.Task[CompletedPart]],
        completed_parts: list[CompletedPart],
    ) -> None:
        first_error: BaseException | None = None
        for finished in done:
            exc = finished.exception()
            if exc is not None:
                if first_error is None:
                    first_error = exc
            else:
                completed_parts.append(finished.result())
        if first_error is not None:
            raise first_error

    async def _flush_stream_parts(
        self,
        spec: _StreamTarget,
        state: _StreamState,
        buf: bytearray,
    ) -> None:
        use_checksum = bool(spec.options.get("checksum_sha256", True))
        while len(buf) >= spec.part_size:
            if not state.upload_id:
                upload = await self.acreate_multipart_upload(
                    spec.key,
                    content_type=spec.media,
                    filename=spec.filename,
                    **spec.options,
                )
                state.upload_id = upload.upload_id
            state.part_num += 1
            if state.part_num > MAX_PART_NUMBER:
                raise FileTooLarge
            piece = bytes(buf[: spec.part_size])
            del buf[: spec.part_size]
            state.in_flight.add(
                asyncio.create_task(
                    self.aupload_part(
                        spec.key,
                        state.upload_id,
                        state.part_num,
                        piece,
                        checksum_sha256=use_checksum,
                    )
                )
            )
            if len(state.in_flight) >= spec.workers:
                done, pending = await asyncio.wait(
                    state.in_flight, return_when=asyncio.FIRST_COMPLETED
                )
                state.in_flight = pending
                self._collect_completed_parts(done, state.completed_parts)

    async def _stream_multipart(
        self,
        chunks: AsyncIterator[bytes],
        spec: _StreamTarget,
    ) -> StoredFile:
        hasher = hashlib.sha256()
        total = 0
        buf = bytearray()
        state = _StreamState("", 0, set(), [], 0, "")
        try:
            async for chunk in chunks:
                total += len(chunk)
                if total > spec.limit:
                    raise FileTooLarge
                hasher.update(chunk)
                buf.extend(chunk)
                if len(buf) >= spec.part_size:
                    await self._flush_stream_parts(spec, state, buf)
            if not state.upload_id:
                return await self.aput_object(
                    spec.key,
                    bytes(buf),
                    content_type=spec.media,
                    filename=spec.filename,
                    max_bytes=spec.limit,
                    **spec.options,
                )
            state.total = total
            state.digest = hasher.hexdigest()
            return await self._finish_stream_multipart(spec, state, buf)
        except BaseException:
            await self._abort_quietly(
                state.in_flight, spec.key, state.upload_id or None
            )
            raise

    # ---- Object Listing, Metadata, Copy, Batch Delete ----

    async def alist_objects_page(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
        continuation_token: str | None = None,
        start_after: str | None = None,
    ) -> ListObjectsPage:
        _whole(max_keys, "max_keys", 1)
        full_prefix = f"{self.settings.prefix}{prefix}"
        query: list[tuple[str, str]] = [
            ("list-type", "2"),
            ("max-keys", str(min(max_keys, 1000))),
        ]
        if full_prefix:
            query.append(("prefix", full_prefix))
        if delimiter is not None:
            query.append(("delimiter", delimiter))
        if continuation_token is not None:
            query.append(("continuation-token", continuation_token))
        if start_after is not None:
            query.append(("start-after", f"{self.settings.prefix}{start_after}"))
        reply = await self._send(
            "GET",
            self._target,
            "",
            query=query,
            limit=CONTROL_PLANE_MAX_BYTES,
        )
        _raise_for_status(reply.status)
        return _parse_list_objects(reply.body, self.settings.prefix)

    def list_objects_page(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
        continuation_token: str | None = None,
        start_after: str | None = None,
    ) -> ListObjectsPage:
        return self._run_blocking(
            self.alist_objects_page(
                prefix=prefix,
                delimiter=delimiter,
                max_keys=max_keys,
                continuation_token=continuation_token,
                start_after=start_after,
            )
        )

    async def alist_objects(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
        start_after: str | None = None,
    ) -> AsyncIterator[ObjectSummary]:
        token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(MAX_LIST_PAGES):
            page = await self.alist_objects_page(
                prefix=prefix,
                delimiter=delimiter,
                max_keys=max_keys,
                continuation_token=token,
                start_after=start_after,
            )
            for item in page.contents:
                yield item
            if not page.is_truncated or not page.next_continuation_token:
                return
            if page.next_continuation_token in seen_tokens:
                raise StorageUnavailable
            seen_tokens.add(page.next_continuation_token)
            token = page.next_continuation_token
        raise StorageUnavailable

    def list_objects(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
        start_after: str | None = None,
    ) -> Iterator[ObjectSummary]:
        token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(MAX_LIST_PAGES):
            page = self.list_objects_page(
                prefix=prefix,
                delimiter=delimiter,
                max_keys=max_keys,
                continuation_token=token,
                start_after=start_after,
            )
            yield from page.contents
            if not page.is_truncated or not page.next_continuation_token:
                return
            if page.next_continuation_token in seen_tokens:
                raise StorageUnavailable
            seen_tokens.add(page.next_continuation_token)
            token = page.next_continuation_token
        raise StorageUnavailable

    async def ahead_object(
        self, key: str, *, version_id: str | None = None
    ) -> ObjectMetadata:
        query = (("versionId", version_id),) if version_id is not None else ()
        reply = await self._call("HEAD", key, query=query)
        _raise_for_status(reply.status)
        return _parse_head_object(key, reply.headers)

    def head_object(self, key: str, *, version_id: str | None = None) -> ObjectMetadata:
        return self._run_blocking(self.ahead_object(key, version_id=version_id))

    async def acopy_object(
        self,
        source_key: str,
        dest_key: str | None = None,
        **options: Unpack[CopyOptions],
    ) -> CopyResult:
        src_name = self._name(source_key)
        target_key = _new_key() if dest_key is None else dest_key
        raw_src_bucket = options.get("source_bucket")
        src_bucket = (
            self.settings.bucket
            if raw_src_bucket is None
            else _check_bucket(raw_src_bucket)
        )
        headers = _copy_headers(src_bucket, src_name, options)
        reply = await self._call(
            "PUT", target_key, headers=headers, limit=CONTROL_PLANE_MAX_BYTES
        )
        _raise_for_status(reply.status)
        return _parse_copy_result(reply.body, reply.headers)

    def copy_object(
        self,
        source_key: str,
        dest_key: str | None = None,
        **options: Unpack[CopyOptions],
    ) -> CopyResult:
        return self._run_blocking(self.acopy_object(source_key, dest_key, **options))

    async def adelete_objects(
        self,
        keys: Sequence[str | tuple[str, str]],
        *,
        quiet: bool = False,
    ) -> DeleteResult:
        if not keys:
            return DeleteResult((), ())
        items = [
            (self._name(item), None)
            if isinstance(item, str)
            else (self._name(item[0]), item[1])
            for item in keys
        ]
        deleted: list[DeletedObject] = []
        errors: list[DeleteError] = []
        for offset in range(0, len(items), MAX_DELETE_BATCH):
            batch = items[offset : offset + MAX_DELETE_BATCH]
            body = _delete_objects_xml(batch, quiet=quiet)
            headers = {
                "content-type": "application/xml",
                "content-md5": _content_md5(body),
            }
            reply = await self._send(
                "POST",
                self._target,
                "",
                body=body,
                headers=headers,
                query=(("delete", ""),),
                idempotent=all(vid is not None for _, vid in batch),
                limit=CONTROL_PLANE_MAX_BYTES,
            )
            _raise_for_status(reply.status)
            result = _parse_delete_result(reply.body, self.settings.prefix)
            deleted.extend(result.deleted)
            errors.extend(result.errors)
        return DeleteResult(tuple(deleted), tuple(errors))

    def delete_objects(
        self,
        keys: Sequence[str | tuple[str, str]],
        *,
        quiet: bool = False,
    ) -> DeleteResult:
        return self._run_blocking(self.adelete_objects(keys, quiet=quiet))

    # ---- Presigned URLs & POST ----

    def _presign_expires(self, expires: int | None) -> int:
        settings = self.settings
        seconds = settings.presign_default_seconds if expires is None else expires
        _whole(seconds, "expires", 1)
        if seconds > settings.presign_max_seconds:
            raise ValueError(f"expires must be at most {settings.presign_max_seconds}")
        return seconds

    def _presign_with_creds(
        self,
        creds: Credentials,
        method: Literal["GET", "PUT", "HEAD", "DELETE"],
        key: str,
        expires: int | None,
        headers: dict[str, str],
        query: Sequence[tuple[str, str]] = (),
    ) -> PresignedURL:
        seconds = self._presign_expires(expires)
        now = self._now()
        signer = self._signer_from(creds)
        url = signer.presign(
            method, self._target, self._name(key), headers, seconds, now, query=query
        )
        return PresignedURL(url, method, key, now + timedelta(seconds=seconds), headers)

    def _presign(
        self,
        method: Literal["GET", "PUT", "HEAD", "DELETE"],
        key: str,
        expires: int | None,
        headers: dict[str, str],
        query: Sequence[tuple[str, str]] = (),
    ) -> PresignedURL:
        try:
            creds = self._provider.resolve_sync()
        except (StorageAccessDenied, StorageUnavailable):
            if self._client is None and self._loop_thread is None:
                raise
            return self._run_blocking(
                self._apresign(method, key, expires, headers, query=query)
            )
        return self._presign_with_creds(
            creds, method, key, expires, headers, query=query
        )

    async def _apresign(
        self,
        method: Literal["GET", "PUT", "HEAD", "DELETE"],
        key: str,
        expires: int | None,
        headers: dict[str, str],
        query: Sequence[tuple[str, str]] = (),
    ) -> PresignedURL:
        creds = await self._provider.aresolve(self._client)
        return self._presign_with_creds(
            creds, method, key, expires, headers, query=query
        )

    def _presign_get_query(
        self,
        response_content_disposition: str | None,
        response_content_type: str | None,
        version_id: str | None,
    ) -> list[tuple[str, str]]:
        query: list[tuple[str, str]] = []
        if response_content_disposition is not None:
            query.append(
                (
                    "response-content-disposition",
                    _validate_header_value(response_content_disposition),
                )
            )
        if response_content_type is not None:
            normalized = core.normalize_content_type(response_content_type)
            if not response_content_type or normalized != response_content_type.lower():
                raise ValueError("content_type must be a valid media type")
            query.append(("response-content-type", normalized))
        if version_id is not None:
            query.append(("versionId", _validate_header_value(version_id)))
        return query

    def presign_get(
        self,
        key: str,
        *,
        expires: int | None = None,
        response_content_disposition: str | None = None,
        response_content_type: str | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = self._presign_get_query(
            response_content_disposition, response_content_type, version_id
        )
        return self._presign("GET", key, expires, {}, query=query)

    async def apresign_get(
        self,
        key: str,
        *,
        expires: int | None = None,
        response_content_disposition: str | None = None,
        response_content_type: str | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = self._presign_get_query(
            response_content_disposition, response_content_type, version_id
        )
        return await self._apresign("GET", key, expires, {}, query=query)

    def _presign_put_parts(
        self, key: str | None, content_type: str | None
    ) -> tuple[str, dict[str, str]]:
        headers: dict[str, str] = {}
        if content_type is not None:
            normalized = core.normalize_content_type(content_type)
            if not content_type or normalized != content_type.lower():
                raise ValueError("content_type must be a valid media type")
            headers["content-type"] = normalized
        target_key = _new_key() if key is None else key
        return target_key, headers

    def presign_put(
        self,
        key: str | None = None,
        *,
        expires: int | None = None,
        content_type: str | None = None,
    ) -> PresignedURL:
        target_key, headers = self._presign_put_parts(key, content_type)
        return self._presign("PUT", target_key, expires, headers)

    async def apresign_put(
        self,
        key: str | None = None,
        *,
        expires: int | None = None,
        content_type: str | None = None,
    ) -> PresignedURL:
        target_key, headers = self._presign_put_parts(key, content_type)
        return await self._apresign("PUT", target_key, expires, headers)

    def presign_head(
        self,
        key: str,
        *,
        expires: int | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = (
            (("versionId", _validate_header_value(version_id)),)
            if version_id is not None
            else ()
        )
        return self._presign("HEAD", key, expires, {}, query=query)

    async def apresign_head(
        self,
        key: str,
        *,
        expires: int | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = (
            (("versionId", _validate_header_value(version_id)),)
            if version_id is not None
            else ()
        )
        return await self._apresign("HEAD", key, expires, {}, query=query)

    def presign_delete(
        self,
        key: str,
        *,
        expires: int | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = (
            (("versionId", _validate_header_value(version_id)),)
            if version_id is not None
            else ()
        )
        return self._presign("DELETE", key, expires, {}, query=query)

    async def apresign_delete(
        self,
        key: str,
        *,
        expires: int | None = None,
        version_id: str | None = None,
    ) -> PresignedURL:
        query = (
            (("versionId", _validate_header_value(version_id)),)
            if version_id is not None
            else ()
        )
        return await self._apresign("DELETE", key, expires, {}, query=query)

    def _presign_post_with_creds(
        self,
        creds: Credentials,
        key: str | None,
        options: PresignPostOptions,
    ) -> PresignedPost:
        seconds = self._presign_expires(options.get("expires"))
        target_key = _new_key() if key is None else key
        key_path = self._name(target_key)
        casing = _validate_field_casing(options.get("field_casing"))
        fields, conditions = _presign_post_parts(options)
        now = self._now()
        signer = self._signer_from(creds)
        url, post_fields = signer.presign_post(
            self._target,
            self.settings.bucket,
            key_path,
            seconds,
            now,
            policy=_PostPolicy(
                conditions=conditions,
                fields=fields,
                field_casing=casing,
            ),
        )
        return PresignedPost(
            url=url,
            key=target_key,
            fields=post_fields,
            expires_at=now + timedelta(seconds=seconds),
        )

    def presign_post(
        self,
        key: str | None = None,
        **options: Unpack[PresignPostOptions],
    ) -> PresignedPost:
        try:
            creds = self._provider.resolve_sync()
        except (StorageAccessDenied, StorageUnavailable):
            if self._client is None and self._loop_thread is None:
                raise
            return self._run_blocking(self.apresign_post(key, **options))
        return self._presign_post_with_creds(creds, key, options)

    async def apresign_post(
        self,
        key: str | None = None,
        **options: Unpack[PresignPostOptions],
    ) -> PresignedPost:
        creds = await self._provider.aresolve(self._client)
        return self._presign_post_with_creds(creds, key, options)

    # ---- Bucket & Object Admin ----

    async def ahead_bucket(self, bucket: str | None = None) -> bool:
        reply = await self._send("HEAD", self._bucket_target(bucket), "")
        if reply.status == STATUS_NOT_FOUND:
            return False
        _raise_for_status(reply.status)
        return True

    def head_bucket(self, bucket: str | None = None) -> bool:
        return self._run_blocking(self.ahead_bucket(bucket))

    async def acreate_bucket(
        self,
        bucket: str | None = None,
        *,
        region: str | None = None,
        acl: str | None = None,
    ) -> None:
        effective_region = (
            self.settings.region if region is None else _check_region(region)
        )
        body = _create_bucket_xml(effective_region)
        headers: dict[str, str] = {}
        if body:
            headers["content-type"] = "application/xml"
        if acl is not None:
            headers["x-amz-acl"] = _validate_header_value(acl)
        target = self._bucket_target(bucket, region=effective_region)
        reply = await self._send(
            "PUT",
            target,
            "",
            body=body,
            headers=headers,
            signing_region=effective_region,
        )
        _raise_for_status(reply.status)

    def create_bucket(
        self,
        bucket: str | None = None,
        *,
        region: str | None = None,
        acl: str | None = None,
    ) -> None:
        self._run_blocking(self.acreate_bucket(bucket, region=region, acl=acl))

    async def adelete_bucket(self, bucket: str | None = None) -> None:
        reply = await self._send("DELETE", self._bucket_target(bucket), "")
        _raise_for_status(reply.status)

    def delete_bucket(self, bucket: str | None = None) -> None:
        self._run_blocking(self.adelete_bucket(bucket))

    async def alist_buckets(self) -> tuple[BucketInfo, ...]:
        reply = await self._send(
            "GET", self._service, "", limit=CONTROL_PLANE_MAX_BYTES
        )
        _raise_for_status(reply.status)
        return _parse_buckets(reply.body)

    def list_buckets(self) -> tuple[BucketInfo, ...]:
        return self._run_blocking(self.alist_buckets())

    async def aget_bucket_versioning(
        self, bucket: str | None = None
    ) -> Literal["Enabled", "Suspended", "Disabled"]:
        reply = await self._send(
            "GET",
            self._bucket_target(bucket),
            "",
            query=(("versioning", ""),),
            limit=CONTROL_PLANE_MAX_BYTES,
        )
        _raise_for_status(reply.status)
        _check_xml_error_body(reply.body)
        status = _xml_str(_parse_xml(reply.body), "Status")
        if status == "Enabled":
            return "Enabled"
        if status == "Suspended":
            return "Suspended"
        return "Disabled"

    def get_bucket_versioning(
        self, bucket: str | None = None
    ) -> Literal["Enabled", "Suspended", "Disabled"]:
        return self._run_blocking(self.aget_bucket_versioning(bucket))

    async def aput_bucket_versioning(
        self,
        status: Literal["Enabled", "Suspended"],
        *,
        bucket: str | None = None,
    ) -> None:
        body = _versioning_xml(status)
        reply = await self._send(
            "PUT",
            self._bucket_target(bucket),
            "",
            body=body,
            headers={"content-type": "application/xml"},
            query=(("versioning", ""),),
        )
        _raise_for_status(reply.status)

    def put_bucket_versioning(
        self,
        status: Literal["Enabled", "Suspended"],
        *,
        bucket: str | None = None,
    ) -> None:
        self._run_blocking(self.aput_bucket_versioning(status, bucket=bucket))

    async def alist_object_versions_page(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        key_marker: str | None = None,
        version_id_marker: str | None = None,
        max_keys: int = 1000,
    ) -> ListVersionsPage:
        _whole(max_keys, "max_keys", 1)
        full_prefix = f"{self.settings.prefix}{prefix}"
        query: list[tuple[str, str]] = [
            ("versions", ""),
            ("max-keys", str(min(max_keys, 1000))),
        ]
        if full_prefix:
            query.append(("prefix", full_prefix))
        if delimiter is not None:
            query.append(("delimiter", delimiter))
        if key_marker is not None:
            query.append(("key-marker", f"{self.settings.prefix}{key_marker}"))
        if version_id_marker is not None:
            query.append(("version-id-marker", version_id_marker))
        reply = await self._send(
            "GET",
            self._target,
            "",
            query=query,
            limit=CONTROL_PLANE_MAX_BYTES,
        )
        _raise_for_status(reply.status)
        return _parse_list_versions(reply.body, self.settings.prefix)

    def list_object_versions_page(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        key_marker: str | None = None,
        version_id_marker: str | None = None,
        max_keys: int = 1000,
    ) -> ListVersionsPage:
        return self._run_blocking(
            self.alist_object_versions_page(
                prefix=prefix,
                delimiter=delimiter,
                key_marker=key_marker,
                version_id_marker=version_id_marker,
                max_keys=max_keys,
            )
        )

    async def alist_object_versions(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
    ) -> AsyncIterator[ObjectVersion]:
        key_marker: str | None = None
        vid_marker: str | None = None
        seen_markers: set[tuple[str, str | None]] = set()
        for _ in range(MAX_LIST_PAGES):
            page = await self.alist_object_versions_page(
                prefix=prefix,
                delimiter=delimiter,
                key_marker=key_marker,
                version_id_marker=vid_marker,
                max_keys=max_keys,
            )
            for item in page.versions:
                yield item
            if not page.is_truncated or not page.next_key_marker:
                return
            marker = (page.next_key_marker, page.next_version_id_marker)
            if marker in seen_markers:
                raise StorageUnavailable
            seen_markers.add(marker)
            key_marker, vid_marker = marker
        raise StorageUnavailable

    def list_object_versions(
        self,
        *,
        prefix: str = "",
        delimiter: str | None = None,
        max_keys: int = 1000,
    ) -> Iterator[ObjectVersion]:
        key_marker: str | None = None
        vid_marker: str | None = None
        seen_markers: set[tuple[str, str | None]] = set()
        for _ in range(MAX_LIST_PAGES):
            page = self.list_object_versions_page(
                prefix=prefix,
                delimiter=delimiter,
                key_marker=key_marker,
                version_id_marker=vid_marker,
                max_keys=max_keys,
            )
            yield from page.versions
            if not page.is_truncated or not page.next_key_marker:
                return
            marker = (page.next_key_marker, page.next_version_id_marker)
            if marker in seen_markers:
                raise StorageUnavailable
            seen_markers.add(marker)
            key_marker, vid_marker = marker
        raise StorageUnavailable

    async def adelete_object_version(self, key: str, version_id: str) -> bool:
        reply = await self._call("DELETE", key, query=(("versionId", version_id),))
        if reply.status == STATUS_NOT_FOUND:
            return False
        _raise_for_status(reply.status)
        return True

    def delete_object_version(self, key: str, version_id: str) -> bool:
        return self._run_blocking(self.adelete_object_version(key, version_id))

    async def aget_object_tagging(
        self, key: str, *, version_id: str | None = None
    ) -> dict[str, str]:
        query: list[tuple[str, str]] = [("tagging", "")]
        if version_id is not None:
            query.append(("versionId", _validate_header_value(version_id)))
        reply = await self._call("GET", key, query=query, limit=CONTROL_PLANE_MAX_BYTES)
        _raise_for_status(reply.status)
        return _parse_tagging(reply.body)

    def get_object_tagging(
        self, key: str, *, version_id: str | None = None
    ) -> dict[str, str]:
        return self._run_blocking(self.aget_object_tagging(key, version_id=version_id))

    async def aput_object_tagging(
        self,
        key: str,
        tags: Mapping[str, str],
        *,
        version_id: str | None = None,
    ) -> None:
        _validate_tags(tags)
        body = _tagging_xml(tags)
        query: list[tuple[str, str]] = [("tagging", "")]
        if version_id is not None:
            query.append(("versionId", _validate_header_value(version_id)))
        reply = await self._call(
            "PUT",
            key,
            body=body,
            headers={
                "content-type": "application/xml",
                "content-md5": _content_md5(body),
            },
            query=query,
        )
        _raise_for_status(reply.status)

    def put_object_tagging(
        self,
        key: str,
        tags: Mapping[str, str],
        *,
        version_id: str | None = None,
    ) -> None:
        self._run_blocking(self.aput_object_tagging(key, tags, version_id=version_id))

    async def adelete_object_tagging(
        self, key: str, *, version_id: str | None = None
    ) -> None:
        query: list[tuple[str, str]] = [("tagging", "")]
        if version_id is not None:
            query.append(("versionId", version_id))
        reply = await self._call("DELETE", key, query=query)
        _raise_for_status(reply.status)

    def delete_object_tagging(self, key: str, *, version_id: str | None = None) -> None:
        self._run_blocking(self.adelete_object_tagging(key, version_id=version_id))


__all__ = [
    "AssumeRoleCredentialProvider",
    "BucketInfo",
    "CompletedMultipartUpload",
    "CompletedPart",
    "ContainerCredentialProvider",
    "CopyOptions",
    "CopyResult",
    "CredentialProvider",
    "Credentials",
    "DefaultCredentialChain",
    "DeleteError",
    "DeleteResult",
    "DeletedObject",
    "EnvCredentialProvider",
    "IMDSv2CredentialProvider",
    "ListObjectsPage",
    "ListPartsPage",
    "ListVersionsPage",
    "MultipartUpload",
    "ObjectMetadata",
    "ObjectSummary",
    "ObjectVersion",
    "PartInfo",
    "PresignPostOptions",
    "PresignedPost",
    "PresignedURL",
    "ProfileCredentialProvider",
    "PutOptions",
    "S3FileStorage",
    "S3Settings",
    "StaticCredentialProvider",
    "WebIdentityCredentialProvider",
]
