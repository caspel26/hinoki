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
import hashlib
import ipaddress
import math
import re
import threading
from collections.abc import AsyncIterator, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Self
from urllib.parse import quote, unquote, urlsplit

from hinoki import context, core
from hinoki.blocking import refuse_event_loop, run_sync
from hinoki.core import ClientResponseTooLargeError, HTTPClientError
from hinoki.fields import Secret
from hinoki.http.clients import ClientResponse, HTTPClient, Retry, Timeouts
from hinoki.http.response import Response
from hinoki.http.stream import Stream
from hinoki.parsers import UploadedFile
from hinoki.settings import MetricsSettings, Settings
from hinoki.storage import (
    DEFAULT_MAX_FILE_BYTES,
    FileStorage,
    FileTooLarge,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
    StoredFile,
    StoredFileNotFound,
    _check_key,
    _download_headers,
    _file_parts,
    _max_size,
    _new_key,
    _response_media,
    _whole,
)

MAX_PRESIGN_SECONDS = 7 * 24 * 3600
MAX_DURATION_SECONDS = 3600
MIN_CHUNK_BYTES = 64 * 1024
MAX_CHUNK_BYTES = 64 * 1024 * 1024
MAX_OBJECT_BYTES = 2**31
MAX_FILENAME_BYTES = 255
SERVICE = "s3"
ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED = "UNSIGNED-PAYLOAD"
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]\Z")
REGION_PATTERN = re.compile(r"[a-z0-9-]{2,32}\Z")
PREFIX_PATTERN = re.compile(r"([a-z0-9_-]+/)*\Z")
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)\Z")
STATUS_DENIED = frozenset({401, 403})
STATUS_BUSY = frozenset({408, 429})
HTTP_SERVER_ERROR = 500
HTTP_OK_LIMIT = 300
STATUS_PARTIAL = 206
STATUS_NOT_FOUND = 404
STATUS_RANGE = 416
_ASCII_SPACE = 0x20
_ASCII_DEL = 0x7F
_NUMERIC_FIELDS = (
    "max_file_bytes",
    "chunk_bytes",
    "max_connections",
    "retries",
    "connect_timeout",
    "timeout",
    "presign_default_seconds",
    "presign_max_seconds",
)


def _has_space_or_control(value: str) -> bool:
    return any(
        ch.isspace() or ord(ch) < _ASCII_SPACE or ord(ch) == _ASCII_DEL for ch in value
    )


def _validate_secret(secret: Secret, name: str) -> None:
    raw = secret.reveal()
    if not raw:
        raise ValueError(f"{name} must not be empty")
    if _has_space_or_control(raw):
        raise ValueError(f"{name} must not contain whitespace or control characters")


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


class S3Settings(Settings):
    """Where and how to reach an S3-compatible bucket.

    ``endpoint`` is the base URL of a compatible server (MinIO); without it the
    AWS endpoint of ``region`` is used. ``path_style`` defaults to on when an
    ``endpoint`` is set. A plain ``http`` endpoint is accepted only on the
    loopback unless ``allow_insecure`` is set. The credentials are secrets: read
    them from the environment or ``*_FILE``. ``prefix`` is prepended to every
    object name (lowercase segments ending in ``/``). Durations are seconds,
    more than 0 and at most 3600; ``timeout`` bounds one whole request.
    ``presign_default_seconds`` must not exceed ``presign_max_seconds``, which
    is at most 604800 (7 days).
    """

    bucket: str
    access_key_id: Secret
    secret_access_key: Secret
    region: str = "us-east-1"
    endpoint: str | None = None
    session_token: Secret | None = None
    path_style: bool | None = None
    allow_insecure: bool = False
    prefix: str = ""
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    chunk_bytes: int = 1024 * 1024
    connect_timeout: float = 5.0
    timeout: float = 30.0
    retries: int = 2
    max_connections: int = 16
    presign_default_seconds: int = 900
    presign_max_seconds: int = 3600

    def validate(self) -> None:
        if not BUCKET_PATTERN.match(self.bucket):
            raise ValueError("bucket must be a valid S3 bucket name")
        if not REGION_PATTERN.match(self.region):
            raise ValueError("region must be a valid region name")
        if not PREFIX_PATTERN.match(self.prefix):
            raise ValueError("prefix must be lowercase segments ending in '/'")
        _validate_secret(self.access_key_id, "access_key_id")
        _validate_secret(self.secret_access_key, "secret_access_key")
        if self.session_token is not None:
            _validate_secret(self.session_token, "session_token")
        self.validate_endpoint()
        self.validate_ranges()

    def validate_endpoint(self) -> None:
        if self.endpoint is None:
            return
        parts = urlsplit(self.endpoint)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("endpoint must be an http or https URL")
        if "@" in parts.netloc or parts.query or parts.fragment:
            raise ValueError("endpoint must not carry credentials or a query")
        try:
            port = parts.port
        except ValueError as error:
            raise ValueError("endpoint port is invalid") from error
        if port is not None and port == 0:
            raise ValueError("endpoint port must be 1 to 65535")
        if parts.path not in {"", "/"}:
            raise ValueError("endpoint must not have a path")
        if _is_ip_literal(parts.hostname) and self.path_style is False:
            raise ValueError("path_style=False cannot be used with an IP endpoint")
        if (
            parts.scheme == "http"
            and not self.allow_insecure
            and not MetricsSettings.on_loopback(parts.hostname)
        ):
            raise ValueError("an http endpoint off the loopback needs allow_insecure")

    def validate_ranges(self) -> None:
        self._reject_bools()
        if not 0 <= self.max_file_bytes <= MAX_OBJECT_BYTES:
            raise ValueError(f"max_file_bytes must be 0 to {MAX_OBJECT_BYTES}")
        if not MIN_CHUNK_BYTES <= self.chunk_bytes <= MAX_CHUNK_BYTES:
            raise ValueError(
                f"chunk_bytes must be {MIN_CHUNK_BYTES} to {MAX_CHUNK_BYTES}"
            )
        if not 1 <= self.max_connections <= 64:  # noqa: PLR2004
            raise ValueError("max_connections must be 1 to 64")
        if not 1 <= self.retries <= 5:  # noqa: PLR2004
            raise ValueError("retries must be 1 to 5")
        for name in ("connect_timeout", "timeout"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 < value <= MAX_DURATION_SECONDS:
                raise ValueError(
                    f"{name} must be more than 0 and at most {MAX_DURATION_SECONDS}"
                )
        if self.timeout < self.connect_timeout:
            raise ValueError("timeout must be at least connect_timeout")
        self.validate_presign()

    def _reject_bools(self) -> None:
        for name in _NUMERIC_FIELDS:
            if isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must not be a boolean")

    def validate_presign(self) -> None:
        if not 1 <= self.presign_max_seconds <= MAX_PRESIGN_SECONDS:
            raise ValueError(f"presign_max_seconds must be 1 to {MAX_PRESIGN_SECONDS}")
        if not 1 <= self.presign_default_seconds <= self.presign_max_seconds:
            raise ValueError("presign_default_seconds must be 1 to presign_max_seconds")


@dataclass(frozen=True, slots=True)
class PresignedURL:
    """A time-limited URL for one object. The URL is a credential: it is hidden
    from ``repr``. ``headers`` must be sent with the request, if any."""

    url: str = field(repr=False)
    method: Literal["GET", "PUT"]
    key: str
    expires_at: datetime
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


def _hmac(key: bytes, message: str) -> bytes:
    return bytes.fromhex(core.hmac_sha256_hex(key, message.encode()))


def _encode(value: str) -> str:
    return quote(value, safe="~")


def _canonical_query(items: list[tuple[str, str]]) -> str:
    pairs = sorted((_encode(name), _encode(value)) for name, value in items)
    return "&".join(f"{name}={value}" for name, value in pairs)


def _canonical_headers(headers: Mapping[str, str]) -> tuple[str, str]:
    pairs = sorted(
        (name.lower(), " ".join(value.split())) for name, value in headers.items()
    )
    block = "".join(f"{name}:{value}\n" for name, value in pairs)
    return block, ";".join(name for name, _ in pairs)


@dataclass(frozen=True, slots=True)
class _Target:
    """Where an object lives: scheme, authority and the path before its name."""

    scheme: str
    host: str
    base_path: str

    def path(self, name: str) -> str:
        return quote(f"{self.base_path}{name}", safe="/~")

    def url(self, name: str) -> str:
        return f"{self.scheme}://{self.host}{self.path(name)}"


def _endpoint_host(scheme: str, hostname: str, port: int | None) -> str:
    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _target(settings: S3Settings) -> _Target:
    path_style = settings.path_style
    if path_style is None:
        path_style = settings.endpoint is not None
    if settings.endpoint is not None:
        parts = urlsplit(settings.endpoint)
        scheme = parts.scheme
        host = _endpoint_host(scheme, parts.hostname or "", parts.port)
    else:
        scheme, host = "https", f"s3.{settings.region}.amazonaws.com"
        if "." in settings.bucket:
            path_style = True  # a dotted name breaks the wildcard certificate
    if path_style:
        return _Target(scheme, host, f"/{settings.bucket}/")
    return _Target(scheme, f"{settings.bucket}.{host}", "/")


@dataclass(frozen=True, slots=True)
class _Signer:
    access_key: Secret
    secret_key: Secret
    region: str
    token: Secret | None = None

    def _signing_key(self, day: str) -> bytes:
        key = _hmac(b"AWS4" + self.secret_key.reveal().encode(), day)
        for part in (self.region, SERVICE, "aws4_request"):
            key = _hmac(key, part)
        return key

    def _scope(self, day: str) -> str:
        return f"{day}/{self.region}/{SERVICE}/aws4_request"

    def signature(
        self,
        method: str,
        path: str,
        query: list[tuple[str, str]],
        headers: Mapping[str, str],
        payload_hash: str,
        stamp: str,
    ) -> str:
        block, signed = _canonical_headers(headers)
        request = "\n".join(
            (method, path, _canonical_query(query), block, signed, payload_hash)
        )
        digest = hashlib.sha256(request.encode()).hexdigest()
        scope = self._scope(stamp[:8])
        to_sign = "\n".join((ALGORITHM, stamp, scope, digest))
        key = self._signing_key(stamp[:8])
        return core.hmac_sha256_hex(key, to_sign.encode())

    def sign_headers(
        self,
        method: str,
        target: _Target,
        name: str,
        headers: Mapping[str, str],
        payload: bytes,
        now: datetime,
    ) -> dict[str, str]:
        """The request headers plus ``authorization`` and the ``x-amz-*`` ones."""
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        payload_hash = hashlib.sha256(payload).hexdigest()
        signed = {
            **headers,
            "host": target.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": stamp,
        }
        if self.token is not None:
            signed["x-amz-security-token"] = self.token.reveal()
        signature = self.signature(
            method, target.path(name), [], signed, payload_hash, stamp
        )
        _, names = _canonical_headers(signed)
        credential = f"{self.access_key.reveal()}/{self._scope(stamp[:8])}"
        signed["authorization"] = (
            f"{ALGORITHM} Credential={credential}, "
            f"SignedHeaders={names}, Signature={signature}"
        )
        del signed["host"]
        return signed

    def presign(
        self,
        method: str,
        target: _Target,
        name: str,
        headers: Mapping[str, str],
        expires: int,
        now: datetime,
    ) -> str:
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        signed = {**headers, "host": target.host}
        _, names = _canonical_headers(signed)
        credential = f"{self.access_key.reveal()}/{self._scope(stamp[:8])}"
        query = [
            ("X-Amz-Algorithm", ALGORITHM),
            ("X-Amz-Credential", credential),
            ("X-Amz-Date", stamp),
            ("X-Amz-Expires", str(expires)),
            ("X-Amz-SignedHeaders", names),
        ]
        if self.token is not None:
            query.append(("X-Amz-Security-Token", self.token.reveal()))
        signature = self.signature(
            method, target.path(name), query, signed, UNSIGNED, stamp
        )
        query.append(("X-Amz-Signature", signature))
        return f"{target.url(name)}?{_canonical_query(query)}"


def _raise_for_status(status: int) -> None:
    """Map an S3 status to a typed error; the reply body is never read."""
    if status < HTTP_OK_LIMIT:
        return
    if status == STATUS_NOT_FOUND:
        raise StoredFileNotFound
    if status in STATUS_DENIED:
        raise StorageAccessDenied
    if status in STATUS_BUSY or status >= HTTP_SERVER_ERROR:
        raise StorageUnavailable
    raise StorageError


def _header_name(name: str) -> str:
    return quote(name.encode()[:MAX_FILENAME_BYTES].decode(errors="ignore"), safe="")


class _LoopThread:
    """Dedicated event loop thread for standalone sync S3FileStorage use."""

    def __init__(self, shutdown_timeout: float = 5.0) -> None:
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.shutdown_timeout = shutdown_timeout
        self.thread = threading.Thread(
            target=self._run, name="hinoki-s3-loop", daemon=True
        )

    def start(self) -> None:
        self.thread.start()
        self.ready.wait()

    def run[T](self, coroutine: Coroutine[object, None, T]) -> T:
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise

    def stop(self) -> None:
        if not self.thread.is_alive():
            return
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=self.shutdown_timeout)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.ready.set()
        self.loop.run_forever()
        try:
            self._cancel_pending()
        finally:
            self.loop.close()

    def _cancel_pending(self) -> None:
        pending = asyncio.all_tasks(self.loop)
        if pending:
            for task in pending:
                task.cancel()
            self.loop.run_until_complete(
                asyncio.wait(pending, timeout=self.shutdown_timeout)
            )
        self.loop.run_until_complete(self.loop.shutdown_asyncgens())


class S3FileStorage(FileStorage):
    """``FileStorage`` over an S3-compatible bucket.

    Create it anywhere (no I/O happens); ``FileStorageModule`` calls ``start()``
    in each worker, which opens the one ``HTTPClient``. Standalone callers can
    use ``with S3FileStorage(...) as storage:`` (sync) or ``async with`` (async).
    ``client`` lets a test pass a fake one. There is no total quota, and ``save``
    sends the object in one PUT of at most ``max_file_bytes``.
    """

    def __init__(
        self,
        settings: S3Settings,
        *,
        client: HTTPClient | None = None,
        clock: type[datetime] = datetime,
    ) -> None:
        self.settings = settings
        self.max_file_bytes = settings.max_file_bytes
        self._signer = _Signer(
            settings.access_key_id,
            settings.secret_access_key,
            settings.region,
            settings.session_token,
        )
        self._target = _target(settings)
        self._client = client
        self._owns_client = client is None
        self._loop_thread: _LoopThread | None = None
        self._clock = clock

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
            retry=Retry(attempts=settings.retries),
            max_per_origin=settings.max_connections,
            max_response_bytes=settings.chunk_bytes + MIN_CHUNK_BYTES,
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
        _check_key(key)
        return f"{self.settings.prefix}{key}"

    async def _call(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        headers: Mapping[str, str] | None = None,
        limit: int | None = None,
    ) -> ClientResponse:
        name = self._name(key)
        client = self._client
        if client is None:
            raise StorageUnavailable("storage module is not started")
        signed = self._signer.sign_headers(
            method, self._target, name, headers or {}, body, self._now()
        )
        try:
            transport_limit = max(limit, MIN_CHUNK_BYTES) if limit is not None else None
            return await client.arequest(
                method,
                self._target.url(name),
                headers=signed,
                data=body or None,
                max_response_bytes=transport_limit,
            )
        except ClientResponseTooLargeError:
            raise FileTooLarge from None
        except HTTPClientError:
            raise StorageUnavailable from None

    async def asave(
        self,
        file: UploadedFile | bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
    ) -> StoredFile:
        content, media, name = _file_parts(file, content_type, filename)
        if len(content) > _max_size(max_bytes, self.max_file_bytes):
            raise FileTooLarge
        key = _new_key()
        headers = {"content-type": media}
        if name:
            headers["x-amz-meta-filename"] = _header_name(name)
        reply = await self._call("PUT", key, body=content, headers=headers)
        _raise_for_status(reply.status)
        digest = hashlib.sha256(content).hexdigest()
        return StoredFile(key, len(content), media, digest, name)

    def save(
        self,
        file: UploadedFile | bytes,
        *,
        content_type: str | None = None,
        filename: str | None = None,
        max_bytes: int | None = None,
    ) -> StoredFile:
        return self._run_blocking(
            self.asave(
                file, content_type=content_type, filename=filename, max_bytes=max_bytes
            )
        )

    async def aread(self, key: str, *, max_bytes: int | None = None) -> bytes:
        limit = _max_size(max_bytes, self.max_file_bytes)
        reply = await self._call(
            "GET",
            key,
            headers={"range": f"bytes=0-{limit}"},
            limit=limit + 1,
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
        """Whether the object existed. S3 answers 204 either way, so this is a
        HEAD followed by a DELETE and is not atomic."""
        if not await self.aexists(key):
            return False
        _raise_for_status((await self._call("DELETE", key)).status)
        return True

    def delete(self, key: str) -> bool:
        return self._run_blocking(self.adelete(key))

    async def _first_chunk(self, key: str, limit: int, chunk: int) -> _Chunk:
        try:
            reply = await self._call(
                "GET", key, headers={"range": f"bytes=0-{chunk - 1}"}, limit=chunk
            )
        except FileTooLarge:
            raise StorageUnavailable from None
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
            try:
                reply = await self._call("GET", key, headers=headers, limit=chunk)
            except FileTooLarge:
                raise StorageUnavailable from None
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
        """Yield the object in ranged pieces of at most ``chunk_bytes``; the size
        limit is checked before the first piece, and a change of the object
        while streaming fails the stream instead of mixing versions."""
        limit = _max_size(max_bytes, self.max_file_bytes)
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
    ) -> Response:
        chunk = self.settings.chunk_bytes
        first = await self._first_chunk(key, self.max_file_bytes, chunk)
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

    def presign_get(self, key: str, *, expires: int | None = None) -> PresignedURL:
        """A URL that reads ``key`` until it expires; no request is made."""
        return self._presign("GET", key, expires, {})

    def presign_put(
        self,
        key: str | None = None,
        *,
        expires: int | None = None,
        content_type: str | None = None,
    ) -> PresignedURL:
        """A URL that writes one object, under a new key unless ``key`` is
        given. With ``content_type`` the upload must send that header. S3 does
        not enforce a size on a presigned PUT."""
        headers: dict[str, str] = {}
        if content_type is not None:
            normalized = core.normalize_content_type(content_type)
            if normalized != content_type.lower():
                raise ValueError("content_type must be a valid media type")
            headers["content-type"] = normalized
        target_key = _new_key() if key is None else key
        return self._presign("PUT", target_key, expires, headers)

    def _presign(
        self,
        method: Literal["GET", "PUT"],
        key: str,
        expires: int | None,
        headers: dict[str, str],
    ) -> PresignedURL:
        settings = self.settings
        seconds = settings.presign_default_seconds if expires is None else expires
        _whole(seconds, "expires", 1)
        if seconds > settings.presign_max_seconds:
            raise ValueError(f"expires must be at most {settings.presign_max_seconds}")
        now = self._now()
        url = self._signer.presign(
            method, self._target, self._name(key), headers, seconds, now
        )
        return PresignedURL(url, method, key, now + timedelta(seconds=seconds), headers)


@dataclass(frozen=True, slots=True)
class _Chunk:
    body: bytes
    total: int
    etag: str
    headers: Mapping[str, str]


def _total_size(reply: ClientResponse) -> int:
    if reply.status != STATUS_PARTIAL:
        raise StorageUnavailable
    match = CONTENT_RANGE.match(reply.headers.get("content-range", ""))
    if match is None or int(match.group(1)) != 0:
        raise StorageUnavailable
    return int(match.group(3))


def _valid_rest_chunk(
    reply: ClientResponse, offset: int, chunk: int, total: int
) -> bool:
    if reply.status != STATUS_PARTIAL or not reply.body:
        return False
    if len(reply.body) > chunk or offset + len(reply.body) > total:
        return False
    match = CONTENT_RANGE.match(reply.headers.get("content-range", ""))
    return match is not None and int(match.group(1)) == offset


__all__ = ["PresignedURL", "S3FileStorage", "S3Settings"]
