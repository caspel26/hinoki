"""Types, settings and XML helpers for S3-compatible storage."""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal, TypedDict
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

from hinoki import core
from hinoki.fields import Secret
from hinoki.settings import MetricsSettings, Settings
from hinoki.storage import DEFAULT_MAX_FILE_BYTES, StorageError

MAX_PRESIGN_SECONDS = 7 * 24 * 3600
MAX_DURATION_SECONDS = 3600
MIN_CHUNK_BYTES = 64 * 1024
MAX_CHUNK_BYTES = 64 * 1024 * 1024
MIN_PART_BYTES = 5 * 1024 * 1024
MAX_PART_BYTES = 512 * 1024 * 1024
DEFAULT_PART_BYTES = 8 * 1024 * 1024
DEFAULT_MULTIPART_THRESHOLD = 16 * 1024 * 1024
DEFAULT_MAX_MULTIPART_BYTES = 5 * 1024 * 1024 * 1024
MAX_MULTIPART_LIMIT = 5 * 1024 * 1024 * 1024 * 1024
MAX_OBJECT_BYTES = 2**31
MAX_FILENAME_BYTES = 255
XML_MAX_DEPTH = 32
XML_MAX_ELEMENTS = 50000
BUCKET_PATTERN = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]\Z")
REGION_PATTERN = re.compile(r"[a-z0-9-]{2,32}\Z")
PREFIX_PATTERN = re.compile(r"([a-z0-9_-]+/)*\Z")
_ENDPOINT_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+\Z")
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
    "multipart_part_bytes",
    "multipart_concurrency",
    "multipart_threshold_bytes",
    "max_multipart_bytes",
    "retry_base_delay",
    "retry_max_delay",
    "retry_deadline",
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


def _validate_token_secret(secret: Secret, name: str) -> None:
    raw = secret.reveal()
    if not raw:
        raise ValueError(f"{name} must not be empty")
    if any(ord(ch) < _ASCII_SPACE or ord(ch) >= _ASCII_DEL for ch in raw):
        raise ValueError(f"{name} contains invalid characters")


def _check_bucket(bucket: str) -> str:
    if not BUCKET_PATTERN.match(bucket):
        raise ValueError("bucket must be a valid S3 bucket name")
    return bucket


def _check_region(region: str) -> str:
    if not REGION_PATTERN.match(region):
        raise ValueError("region must be a valid region name")
    return region


def _validate_header_value(value: str) -> str:
    if any(ord(ch) < _ASCII_SPACE or ord(ch) >= _ASCII_DEL for ch in value):
        raise ValueError("header value contains invalid characters")
    return value


def _is_link_local_imds(hostname: str) -> bool:
    return hostname.lower() in {"169.254.169.254", "fd00:ec2::254"}


def _validate_imds_endpoint(url: str, *, allow_insecure: bool) -> None:
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("imds_endpoint must be an http or https URL")
    if (
        "@" in parts.netloc
        or parts.query
        or parts.fragment
        or parts.path not in {"", "/"}
    ):
        raise ValueError("imds_endpoint must not carry credentials, path or query")
    if (
        parts.scheme == "http"
        and not allow_insecure
        and not MetricsSettings.on_loopback(parts.hostname)
        and not _is_link_local_imds(parts.hostname)
    ):
        raise ValueError(
            "an http imds_endpoint off link-local/loopback needs allow_insecure"
        )


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return True


def _normalize_endpoint_path(path: str) -> str:
    if path in {"", "/"}:
        return ""
    trimmed = path[:-1] if path.endswith("/") else path
    segments = trimmed[1:].split("/")
    for seg in segments:
        if not seg or seg in {".", ".."} or not _ENDPOINT_SEGMENT.match(seg):
            raise ValueError("endpoint path contains an invalid or ambiguous segment")
    return "/" + "/".join(segments)


def _validate_endpoint_url(
    url: str,
    *,
    allow_insecure: bool,
    path_style: bool | None,
    allow_path: bool = False,
) -> None:
    parts = urlsplit(url)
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
    if allow_path:
        _normalize_endpoint_path(parts.path)
    elif parts.path not in {"", "/"}:
        raise ValueError("endpoint must not have a path")
    if _is_ip_literal(parts.hostname) and path_style is False:
        raise ValueError("path_style=False cannot be used with an IP endpoint")
    if (
        parts.scheme == "http"
        and not allow_insecure
        and not MetricsSettings.on_loopback(parts.hostname)
    ):
        raise ValueError("an http endpoint off the loopback needs allow_insecure")


class S3Settings(Settings):
    """Where and how to reach an S3-compatible bucket."""

    bucket: str
    access_key_id: Secret | None = None
    secret_access_key: Secret | None = None
    region: str = "us-east-1"
    endpoint: str | None = None
    session_token: Secret | None = None
    path_style: bool | None = None
    dualstack: bool = False
    allow_insecure: bool = False
    prefix: str = ""
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    chunk_bytes: int = 1024 * 1024
    multipart_part_bytes: int = DEFAULT_PART_BYTES
    multipart_concurrency: int = 4
    multipart_threshold_bytes: int = DEFAULT_MULTIPART_THRESHOLD
    max_multipart_bytes: int = DEFAULT_MAX_MULTIPART_BYTES
    connect_timeout: float = 5.0
    timeout: float = 30.0
    retries: int = 2
    retry_base_delay: float = 0.1
    retry_max_delay: float = 5.0
    retry_deadline: float = 30.0
    max_connections: int = 16
    presign_default_seconds: int = 900
    presign_max_seconds: int = 3600
    profile: str | None = None
    role_arn: str | None = None
    role_session_name: str | None = None
    external_id: str | None = None
    sts_endpoint: str | None = None
    use_imds: bool = True
    imds_endpoint: str = "http://169.254.169.254"

    def validate(self) -> None:
        _check_bucket(self.bucket)
        _check_region(self.region)
        if not PREFIX_PATTERN.match(self.prefix):
            raise ValueError("prefix must be lowercase segments ending in '/'")
        self._validate_credentials()
        if self.endpoint is not None:
            _validate_endpoint_url(
                self.endpoint,
                allow_insecure=self.allow_insecure,
                path_style=self.path_style,
                allow_path=True,
            )
        if self.sts_endpoint is not None:
            _validate_endpoint_url(
                self.sts_endpoint,
                allow_insecure=self.allow_insecure,
                path_style=None,
            )
        _validate_imds_endpoint(self.imds_endpoint, allow_insecure=self.allow_insecure)
        self.validate_ranges()

    def _validate_credentials(self) -> None:
        if (self.access_key_id is None) != (self.secret_access_key is None):
            raise ValueError(
                "access_key_id and secret_access_key must both be set or both omitted"
            )
        if self.access_key_id is not None:
            _validate_secret(self.access_key_id, "access_key_id")
        if self.secret_access_key is not None:
            _validate_secret(self.secret_access_key, "secret_access_key")
        if self.session_token is not None:
            _validate_secret(self.session_token, "session_token")

    def validate_ranges(self) -> None:
        self._reject_bools()
        if not 0 <= self.max_file_bytes <= MAX_OBJECT_BYTES:
            raise ValueError(f"max_file_bytes must be 0 to {MAX_OBJECT_BYTES}")
        if not MIN_CHUNK_BYTES <= self.chunk_bytes <= MAX_CHUNK_BYTES:
            raise ValueError(
                f"chunk_bytes must be {MIN_CHUNK_BYTES} to {MAX_CHUNK_BYTES}"
            )
        if not MIN_PART_BYTES <= self.multipart_part_bytes <= MAX_PART_BYTES:
            raise ValueError(
                f"multipart_part_bytes must be {MIN_PART_BYTES} to {MAX_PART_BYTES}"
            )
        if not 1 <= self.multipart_concurrency <= 16:  # noqa: PLR2004
            raise ValueError("multipart_concurrency must be 1 to 16")
        if not 0 <= self.multipart_threshold_bytes <= MAX_OBJECT_BYTES:
            raise ValueError("multipart_threshold_bytes is out of range")
        if not 0 <= self.max_multipart_bytes <= MAX_MULTIPART_LIMIT:
            raise ValueError("max_multipart_bytes is out of range")
        if not 1 <= self.max_connections <= 64:  # noqa: PLR2004
            raise ValueError("max_connections must be 1 to 64")
        if not 1 <= self.retries <= 10:  # noqa: PLR2004
            raise ValueError("retries must be 1 to 10")
        self._validate_durations()
        self.validate_presign()

    def _validate_durations(self) -> None:
        for name in ("connect_timeout", "timeout", "retry_deadline"):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 < value <= MAX_DURATION_SECONDS:
                raise ValueError(
                    f"{name} must be more than 0 and at most {MAX_DURATION_SECONDS}"
                )
        if self.timeout < self.connect_timeout:
            raise ValueError("timeout must be at least connect_timeout")
        if (
            not math.isfinite(self.retry_base_delay)
            or not 0 < self.retry_base_delay <= 60  # noqa: PLR2004
        ):
            raise ValueError("retry_base_delay must be more than 0 and at most 60")
        if (
            not math.isfinite(self.retry_max_delay)
            or not self.retry_base_delay <= self.retry_max_delay <= 300  # noqa: PLR2004
        ):
            raise ValueError(
                "retry_max_delay must be at least retry_base_delay and at most 300"
            )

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
    """A time-limited URL for one object; hidden from ``repr``."""

    url: str = field(repr=False)
    method: Literal["GET", "PUT", "HEAD", "DELETE"]
    key: str
    expires_at: datetime
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)


@dataclass(frozen=True, slots=True)
class PresignedPost:
    """A time-limited presigned POST form target and signed policy fields."""

    url: str = field(repr=False)
    key: str
    fields: Mapping[str, str] = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ObjectMetadata:
    """Metadata returned by ``ahead_object`` / ``head_object``."""

    key: str
    size: int
    content_type: str
    etag: str
    last_modified: datetime | None
    metadata: Mapping[str, str]
    version_id: str | None = None
    storage_class: str | None = None
    sse: str | None = None
    cache_control: str | None = None
    content_disposition: str | None = None


@dataclass(frozen=True, slots=True)
class ObjectSummary:
    """One object entry from ``alist_objects`` / ``list_objects``."""

    key: str
    size: int
    etag: str
    last_modified: datetime | None = None
    storage_class: str | None = None


@dataclass(frozen=True, slots=True)
class ListObjectsPage:
    """One page of ``ListObjectsV2`` results."""

    contents: tuple[ObjectSummary, ...]
    common_prefixes: tuple[str, ...]
    is_truncated: bool
    next_continuation_token: str | None = None


@dataclass(frozen=True, slots=True)
class ObjectVersion:
    """One object version or delete marker from ``alist_object_versions``."""

    key: str
    version_id: str
    is_latest: bool
    size: int
    etag: str
    last_modified: datetime | None = None
    is_delete_marker: bool = False


@dataclass(frozen=True, slots=True)
class ListVersionsPage:
    """One page of ``ListObjectVersions`` results."""

    versions: tuple[ObjectVersion, ...]
    common_prefixes: tuple[str, ...]
    is_truncated: bool
    next_key_marker: str | None = None
    next_version_id_marker: str | None = None


@dataclass(frozen=True, slots=True)
class MultipartUpload:
    """Handle for an in-progress multipart upload."""

    key: str
    upload_id: str


@dataclass(frozen=True, slots=True)
class CompletedPart:
    """Uploaded part identifier needed to complete a multipart upload."""

    part_number: int
    etag: str
    checksum_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class PartInfo:
    """Part summary returned by ``alist_parts`` / ``list_parts``."""

    part_number: int
    etag: str
    size: int
    last_modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class ListPartsPage:
    """One page of ``ListParts`` results."""

    key: str
    upload_id: str
    parts: tuple[PartInfo, ...]
    is_truncated: bool
    next_part_number_marker: int | None = None


@dataclass(frozen=True, slots=True)
class CompletedMultipartUpload:
    """Result returned by ``acomplete_multipart_upload``."""

    key: str
    etag: str
    version_id: str | None = None
    checksum_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class CopyResult:
    """Result returned by ``acopy_object`` / ``copy_object``."""

    etag: str
    last_modified: datetime | None = None
    version_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeletedObject:
    """One successfully deleted entry in ``DeleteResult``."""

    key: str
    version_id: str | None = None
    delete_marker: bool = False


@dataclass(frozen=True, slots=True)
class DeleteError:
    """One failed entry in ``DeleteResult`` (no secrets or messages)."""

    key: str
    code: str
    version_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeleteResult:
    """Aggregated outcome of ``adelete_objects`` / ``delete_objects``."""

    deleted: tuple[DeletedObject, ...]
    errors: tuple[DeleteError, ...]


@dataclass(frozen=True, slots=True)
class BucketInfo:
    """One bucket returned by ``alist_buckets`` / ``list_buckets``."""

    name: str
    creation_date: datetime | None = None


type XmlNode = str | dict[str, object] | list[object]


def _parse_xml(raw: bytes) -> dict[str, object]:
    if not raw.strip():
        return {}
    try:
        parsed: object = core.parse_xml_body(raw, XML_MAX_DEPTH, XML_MAX_ELEMENTS)
    except ValueError:
        raise StorageError from None
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items()}
    return {}


def _xml_str(node: Mapping[str, object], key: str, default: str = "") -> str:
    val = node.get(key)
    return val if isinstance(val, str) else default


def _xml_int(node: Mapping[str, object], key: str, default: int = 0) -> int:
    val = node.get(key)
    if isinstance(val, str) and val.isdigit():
        return int(val)
    return default


def _xml_bool(node: Mapping[str, object], key: str) -> bool:
    return _xml_str(node, key).lower() == "true"


def _xml_list(node: Mapping[str, object], key: str) -> list[dict[str, object]]:
    val = node.get(key)
    if isinstance(val, dict):
        return [{str(k): v for k, v in val.items()}]
    if isinstance(val, list):
        return [
            {str(k): v for k, v in item.items()}
            for item in val
            if isinstance(item, dict)
        ]
    return []


def _xml_dict(node: Mapping[str, object], key: str) -> dict[str, object]:
    val = node.get(key)
    if isinstance(val, dict):
        return {str(k): v for k, v in val.items()}
    return {}


def _parse_iso_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(normalized)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except ValueError:
        return None


def _parse_http_dt(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed
    except (ValueError, TypeError):
        return None


def _xml_tag(name: str, text: str) -> str:
    return f"<{name}>{escape(text)}</{name}>"


class PutOptions(TypedDict, total=False):
    """Optional object headers and attributes for put and multipart create."""

    cache_control: str | None
    content_disposition: str | None
    metadata: Mapping[str, str] | None
    tags: Mapping[str, str] | None
    acl: str | None
    sse: Literal["AES256", "aws:kms"] | None
    sse_kms_key_id: str | None
    storage_class: str | None
    checksum_sha256: bool


class CopyOptions(TypedDict, total=False):
    """Optional parameters for ``acopy_object`` / ``copy_object``."""

    source_bucket: str | None
    source_version_id: str | None
    metadata_directive: Literal["COPY", "REPLACE"]
    content_type: str | None
    cache_control: str | None
    content_disposition: str | None
    metadata: Mapping[str, str] | None
    tags: Mapping[str, str] | None
    tagging_directive: Literal["COPY", "REPLACE"] | None
    acl: str | None
    sse: Literal["AES256", "aws:kms"] | None
    sse_kms_key_id: str | None
    storage_class: str | None


class PresignPostOptions(TypedDict, total=False):
    """Optional policy conditions and form fields for ``presign_post``."""

    expires: int | None
    content_type: str | None
    content_type_starts_with: str | None
    min_content_length: int | None
    max_content_length: int | None
    acl: str | None
    success_action_status: str | None
    metadata: Mapping[str, str] | None
    conditions: Sequence[object] | None
    field_casing: Literal["title", "lower"]
    content_type_mode: Literal["media_type", "header"]
