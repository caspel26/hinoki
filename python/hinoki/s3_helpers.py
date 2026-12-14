"""Pure helpers, XML codecs and loop thread for ``hinoki.s3``."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import threading
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, unquote, urlencode

from hinoki import core
from hinoki.http.clients import ClientResponse
from hinoki.s3_types import (
    MAX_FILENAME_BYTES,
    BucketInfo,
    CompletedPart,
    CopyOptions,
    CopyResult,
    DeletedObject,
    DeleteError,
    DeleteResult,
    ListObjectsPage,
    ListPartsPage,
    ListVersionsPage,
    ObjectMetadata,
    ObjectSummary,
    ObjectVersion,
    PartInfo,
    PresignPostOptions,
    PutOptions,
    _parse_http_dt,
    _parse_iso_dt,
    _parse_xml,
    _validate_header_value,
    _xml_bool,
    _xml_dict,
    _xml_int,
    _xml_list,
    _xml_str,
    _xml_tag,
)
from hinoki.storage import (
    MAX_CONTENT_TYPE_BYTES,
    InvalidStorageKey,
    StorageAccessDenied,
    StorageError,
    StorageUnavailable,
    StoredFileNotFound,
)

CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)\Z")
TOKEN_PATTERN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+\Z")
MAX_METADATA_KEY_LEN = 128
MAX_TAGS = 10
MAX_TAG_KEY_LEN = 128
MAX_TAG_VALUE_LEN = 256
_XML_DENIED_CODES = frozenset(
    {
        "AccessDenied",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "AccountProblem",
        "AllAccessDisabled",
    }
)
_XML_NOT_FOUND_CODES = frozenset(
    {"NoSuchKey", "NoSuchBucket", "NoSuchUpload", "NoSuchVersion"}
)
_XML_RETRYABLE_CODES = frozenset(
    {
        "RequestTimeout",
        "SlowDown",
        "InternalError",
        "ServiceUnavailable",
        "Throttling",
        "ThrottlingException",
    }
)
STATUS_DENIED = frozenset({401, 403})
STATUS_BUSY = frozenset({408, 429})
HTTP_SERVER_ERROR = 500
HTTP_OK_LIMIT = 300
STATUS_PARTIAL = 206
STATUS_NOT_FOUND = 404
STATUS_RANGE = 416


def _check_s3_key(key: str) -> None:
    if not key or key.startswith("/") or len(key.encode("utf-8")) > 1024:  # noqa: PLR2004
        raise InvalidStorageKey
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in key):  # noqa: PLR2004
        raise InvalidStorageKey
    if ".." in key.split("/") or "." in key.split("/"):
        raise InvalidStorageKey


def _raise_for_status(status: int) -> None:
    """Map an S3 status to a typed error; the reply body is never exposed."""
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


def _content_md5(data: bytes) -> str:
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    return base64.b64encode(digest).decode()


def _sha256_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def _verify_checksum_header(headers: Mapping[str, str], expected_b64: str) -> None:
    actual = headers.get("x-amz-checksum-sha256")
    if actual is not None and actual != expected_b64:
        raise StorageError


def _validate_metadata(meta: Mapping[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in meta.items():
        if not k or len(k) > MAX_METADATA_KEY_LEN or not TOKEN_PATTERN.match(k):
            raise ValueError("metadata key must be a valid HTTP token")
        clean[k.lower()] = _validate_header_value(v)
    return clean


def _validate_tags(tags: Mapping[str, str]) -> None:
    if len(tags) > MAX_TAGS:
        raise ValueError(f"tags must have at most {MAX_TAGS} entries")
    for k, v in tags.items():
        if not k or len(k) > MAX_TAG_KEY_LEN:
            raise ValueError("tag key must be 1 to 128 characters")
        if len(v) > MAX_TAG_VALUE_LEN:
            raise ValueError("tag value must be at most 256 characters")
        _validate_header_value(k)
        _validate_header_value(v)


def _check_xml_error_body(raw: bytes) -> None:
    if b"<Error>" not in raw:
        return
    parsed = _parse_xml(raw)
    code = _xml_str(parsed, "Code")
    if not code:
        return
    if code in _XML_NOT_FOUND_CODES:
        raise StoredFileNotFound
    if code in _XML_DENIED_CODES:
        raise StorageAccessDenied
    if code in _XML_RETRYABLE_CODES:
        raise StorageUnavailable
    raise StorageError


def _apply_header_options(headers: dict[str, str], options: PutOptions) -> None:
    if (cache := options.get("cache_control")) is not None:
        headers["cache-control"] = _validate_header_value(cache)
    if (disp := options.get("content_disposition")) is not None:
        headers["content-disposition"] = _validate_header_value(disp)
    if (meta := options.get("metadata")) is not None:
        for k, v in _validate_metadata(meta).items():
            headers[f"x-amz-meta-{k}"] = v
    if tags := options.get("tags"):
        _validate_tags(tags)
        headers["x-amz-tagging"] = urlencode(list(tags.items()))


def _apply_common_options(headers: dict[str, str], options: PutOptions) -> None:
    _apply_header_options(headers, options)
    if (acl := options.get("acl")) is not None:
        headers["x-amz-acl"] = _validate_header_value(acl)
    if (sse := options.get("sse")) is not None:
        headers["x-amz-server-side-encryption"] = _validate_header_value(sse)
    if (kms_id := options.get("sse_kms_key_id")) is not None:
        headers["x-amz-server-side-encryption-aws-kms-key-id"] = _validate_header_value(
            kms_id
        )
    if (sc := options.get("storage_class")) is not None:
        headers["x-amz-storage-class"] = _validate_header_value(sc)


def _put_headers(
    media: str,
    filename: str,
    options: PutOptions,
    payload: bytes | None = None,
) -> tuple[dict[str, str], str | None]:
    headers: dict[str, str] = {"content-type": media}
    if filename:
        headers["x-amz-meta-filename"] = _header_name(filename)
    _apply_common_options(headers, options)
    checksum: str | None = None
    if options.get("checksum_sha256") and payload is not None:
        checksum = _sha256_b64(payload)
        headers["x-amz-checksum-sha256"] = checksum
    return headers, checksum


def _copy_headers(
    src_bucket: str,
    src_name: str,
    options: CopyOptions,
) -> dict[str, str]:
    src_path = quote(f"/{src_bucket}/{src_name}", safe="/~")
    if vid := options.get("source_version_id"):
        src_path = f"{src_path}?versionId={quote(vid, safe='')}"
    headers: dict[str, str] = {"x-amz-copy-source": src_path}
    if directive := options.get("metadata_directive"):
        headers["x-amz-metadata-directive"] = directive
    if tag_dir := options.get("tagging_directive"):
        headers["x-amz-tagging-directive"] = tag_dir
    if ct := options.get("content_type"):
        headers["content-type"] = core.normalize_content_type(ct)
    put_opts: PutOptions = {
        "cache_control": options.get("cache_control"),
        "content_disposition": options.get("content_disposition"),
        "metadata": options.get("metadata"),
        "tags": options.get("tags"),
        "acl": options.get("acl"),
        "sse": options.get("sse"),
        "sse_kms_key_id": options.get("sse_kms_key_id"),
        "storage_class": options.get("storage_class"),
    }
    _apply_common_options(headers, put_opts)
    return headers


def _validate_field_casing(value: str | None) -> Literal["title", "lower"]:
    if value is None or value == "title":
        return "title"
    if value == "lower":
        return "lower"
    raise ValueError("field_casing must be 'title' or 'lower'")


def _validate_post_content_type(ct: str, mode: Literal["media_type", "header"]) -> str:
    if mode == "media_type":
        normalized = core.normalize_content_type(ct)
        if not ct or normalized != ct.lower():
            raise ValueError("content_type must be a valid media type")
        return normalized
    if not ct or ct != ct.strip():
        raise ValueError(
            "content_type must not be empty or have leading/trailing whitespace"
        )
    if len(ct) > MAX_CONTENT_TYPE_BYTES:
        raise ValueError(
            f"content_type must be at most {MAX_CONTENT_TYPE_BYTES} characters"
        )
    return _validate_header_value(ct)


def _post_content_type(
    options: PresignPostOptions, fields: dict[str, str], conditions: list[object]
) -> None:
    raw_mode = options.get("content_type_mode")
    if raw_mode is None:
        mode: Literal["media_type", "header"] = "media_type"
    elif raw_mode in {"media_type", "header"}:
        mode = raw_mode
    else:
        raise ValueError("content_type_mode must be 'media_type' or 'header'")
    if (ct := options.get("content_type")) is not None:
        fields["Content-Type"] = _validate_post_content_type(ct, mode)
    if ct_prefix := options.get("content_type_starts_with"):
        conditions.append(
            ["starts-with", "$Content-Type", _validate_header_value(ct_prefix)]
        )


def _post_length_range(options: PresignPostOptions, conditions: list[object]) -> None:
    min_len = options.get("min_content_length")
    max_len = options.get("max_content_length")
    if min_len is None and max_len is None:
        return
    lo = 0 if min_len is None else min_len
    hi = 5 * 1024 * 1024 * 1024 if max_len is None else max_len
    if lo < 0 or hi < lo:
        raise ValueError("invalid content-length-range bounds")
    conditions.append(["content-length-range", lo, hi])


def _presign_post_parts(
    options: PresignPostOptions,
) -> tuple[dict[str, str], list[object]]:
    fields: dict[str, str] = {}
    conditions: list[object] = []
    _post_content_type(options, fields, conditions)
    _post_length_range(options, conditions)
    if (acl := options.get("acl")) is not None:
        fields["acl"] = _validate_header_value(acl)
    if (status := options.get("success_action_status")) is not None:
        fields["success_action_status"] = _validate_header_value(status)
    if (meta := options.get("metadata")) is not None:
        for k, v in _validate_metadata(meta).items():
            fields[f"x-amz-meta-{k}"] = v
    if extra := options.get("conditions"):
        conditions.extend(extra)
    return fields, conditions


def _complete_multipart_xml(parts: Sequence[CompletedPart]) -> bytes:
    ordered = sorted(parts, key=lambda p: p.part_number)
    items = "".join(
        "<Part>"
        f"{_xml_tag('PartNumber', str(p.part_number))}"
        f"{_xml_tag('ETag', p.etag)}"
        f"{_xml_tag('ChecksumSHA256', p.checksum_sha256) if p.checksum_sha256 else ''}"
        "</Part>"
        for p in ordered
    )
    return f"<CompleteMultipartUpload>{items}</CompleteMultipartUpload>".encode()


def _delete_objects_xml(
    items: Sequence[tuple[str, str | None]], *, quiet: bool
) -> bytes:
    quiet_xml = "<Quiet>true</Quiet>" if quiet else ""
    objs = "".join(
        "<Object>"
        f"{_xml_tag('Key', name)}"
        f"{_xml_tag('VersionId', vid) if vid is not None else ''}"
        "</Object>"
        for name, vid in items
    )
    return f"<Delete>{quiet_xml}{objs}</Delete>".encode()


def _tagging_xml(tags: Mapping[str, str]) -> bytes:
    items = "".join(
        f"<Tag>{_xml_tag('Key', k)}{_xml_tag('Value', v)}</Tag>"
        for k, v in tags.items()
    )
    return f"<Tagging><TagSet>{items}</TagSet></Tagging>".encode()


def _versioning_xml(status: str) -> bytes:
    inner = _xml_tag("Status", status)
    return f"<VersioningConfiguration>{inner}</VersioningConfiguration>".encode()


def _create_bucket_xml(region: str | None) -> bytes:
    if not region or region == "us-east-1":
        return b""
    return (
        "<CreateBucketConfiguration>"
        f"{_xml_tag('LocationConstraint', region)}"
        "</CreateBucketConfiguration>"
    ).encode()


def _strip_prefix(raw_key: str, prefix: str) -> str:
    return raw_key.removeprefix(prefix) if prefix else raw_key


def _parse_list_objects(raw: bytes, prefix: str) -> ListObjectsPage:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    contents = tuple(
        ObjectSummary(
            key=_strip_prefix(_xml_str(item, "Key"), prefix),
            size=_xml_int(item, "Size"),
            etag=_xml_str(item, "ETag"),
            last_modified=_parse_iso_dt(_xml_str(item, "LastModified")),
            storage_class=_xml_str(item, "StorageClass") or None,
        )
        for item in _xml_list(parsed, "Contents")
    )
    prefixes = tuple(
        _strip_prefix(_xml_str(item, "Prefix"), prefix)
        for item in _xml_list(parsed, "CommonPrefixes")
    )
    return ListObjectsPage(
        contents=contents,
        common_prefixes=prefixes,
        is_truncated=_xml_bool(parsed, "IsTruncated"),
        next_continuation_token=_xml_str(parsed, "NextContinuationToken") or None,
    )


def _parse_list_versions(raw: bytes, prefix: str) -> ListVersionsPage:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    versions = [
        ObjectVersion(
            key=_strip_prefix(_xml_str(item, "Key"), prefix),
            version_id=_xml_str(item, "VersionId"),
            is_latest=_xml_bool(item, "IsLatest"),
            size=_xml_int(item, "Size"),
            etag=_xml_str(item, "ETag"),
            last_modified=_parse_iso_dt(_xml_str(item, "LastModified")),
            is_delete_marker=False,
        )
        for item in _xml_list(parsed, "Version")
    ]
    markers = [
        ObjectVersion(
            key=_strip_prefix(_xml_str(item, "Key"), prefix),
            version_id=_xml_str(item, "VersionId"),
            is_latest=_xml_bool(item, "IsLatest"),
            size=0,
            etag="",
            last_modified=_parse_iso_dt(_xml_str(item, "LastModified")),
            is_delete_marker=True,
        )
        for item in _xml_list(parsed, "DeleteMarker")
    ]
    prefixes = tuple(
        _strip_prefix(_xml_str(item, "Prefix"), prefix)
        for item in _xml_list(parsed, "CommonPrefixes")
    )
    raw_next_key = _xml_str(parsed, "NextKeyMarker")
    return ListVersionsPage(
        versions=(*versions, *markers),
        common_prefixes=prefixes,
        is_truncated=_xml_bool(parsed, "IsTruncated"),
        next_key_marker=_strip_prefix(raw_next_key, prefix) or None
        if raw_next_key
        else None,
        next_version_id_marker=_xml_str(parsed, "NextVersionIdMarker") or None,
    )


def _parse_list_parts(raw: bytes, key: str, upload_id: str) -> ListPartsPage:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    parts = tuple(
        PartInfo(
            part_number=_xml_int(item, "PartNumber"),
            etag=_xml_str(item, "ETag"),
            size=_xml_int(item, "Size"),
            last_modified=_parse_iso_dt(_xml_str(item, "LastModified")),
        )
        for item in _xml_list(parsed, "Part")
    )
    marker_raw = _xml_str(parsed, "NextPartNumberMarker")
    marker = int(marker_raw) if marker_raw.isdigit() else None
    return ListPartsPage(
        key=key,
        upload_id=upload_id,
        parts=parts,
        is_truncated=_xml_bool(parsed, "IsTruncated"),
        next_part_number_marker=marker,
    )


def _parse_buckets(raw: bytes) -> tuple[BucketInfo, ...]:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    buckets_node = _xml_dict(parsed, "Buckets")
    return tuple(
        BucketInfo(
            name=_xml_str(item, "Name"),
            creation_date=_parse_iso_dt(_xml_str(item, "CreationDate")),
        )
        for item in _xml_list(buckets_node, "Bucket")
        if _xml_str(item, "Name")
    )


def _parse_tagging(raw: bytes) -> dict[str, str]:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    tag_set = _xml_dict(parsed, "TagSet")
    return {
        _xml_str(item, "Key"): _xml_str(item, "Value")
        for item in _xml_list(tag_set, "Tag")
        if _xml_str(item, "Key")
    }


def _parse_head_object(key: str, headers: Mapping[str, str]) -> ObjectMetadata:
    meta: dict[str, str] = {}
    for name, value in headers.items():
        lower = name.lower()
        if lower.startswith("x-amz-meta-"):
            meta_key = lower.removeprefix("x-amz-meta-")
            meta[meta_key] = unquote(value) if meta_key == "filename" else value
    length_raw = headers.get("content-length", "0")
    size = int(length_raw) if length_raw.isdigit() else 0
    return ObjectMetadata(
        key=key,
        size=size,
        content_type=headers.get("content-type", "application/octet-stream"),
        etag=headers.get("etag", ""),
        last_modified=_parse_http_dt(headers.get("last-modified", "")),
        metadata=meta,
        version_id=headers.get("x-amz-version-id"),
        storage_class=headers.get("x-amz-storage-class"),
        sse=headers.get("x-amz-server-side-encryption"),
        cache_control=headers.get("cache-control"),
        content_disposition=headers.get("content-disposition"),
    )


def _parse_copy_result(raw: bytes, headers: Mapping[str, str]) -> CopyResult:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    etag = _xml_str(parsed, "ETag")
    if not etag:
        raise StorageError
    return CopyResult(
        etag=etag,
        last_modified=_parse_iso_dt(_xml_str(parsed, "LastModified")),
        version_id=headers.get("x-amz-version-id"),
    )


def _parse_delete_result(raw: bytes, prefix: str) -> DeleteResult:
    _check_xml_error_body(raw)
    parsed = _parse_xml(raw)
    deleted = tuple(
        DeletedObject(
            key=_strip_prefix(_xml_str(item, "Key"), prefix),
            version_id=_xml_str(item, "VersionId") or None,
            delete_marker=_xml_bool(item, "DeleteMarker"),
        )
        for item in _xml_list(parsed, "Deleted")
    )
    errors = tuple(
        DeleteError(
            key=_strip_prefix(_xml_str(item, "Key"), prefix),
            code=_xml_str(item, "Code"),
            version_id=_xml_str(item, "VersionId") or None,
        )
        for item in _xml_list(parsed, "Error")
    )
    return DeleteResult(deleted=deleted, errors=errors)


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
