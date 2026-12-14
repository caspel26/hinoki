"""AWS Signature Version 4 signing, addressing and presigning for S3."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlsplit

from hinoki import core
from hinoki.fields import Secret
from hinoki.s3_types import _check_bucket, _normalize_endpoint_path

SERVICE = "s3"
ALGORITHM = "AWS4-HMAC-SHA256"
UNSIGNED = "UNSIGNED-PAYLOAD"


def _hmac(key: bytes, message: str) -> bytes:
    return bytes.fromhex(core.hmac_sha256_hex(key, message.encode()))


def _encode(value: str) -> str:
    return quote(value, safe="~")


def _canonical_query(items: Sequence[tuple[str, str]]) -> str:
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
    """Where an object or bucket lives: scheme, authority and base path."""

    scheme: str
    host: str
    base_path: str

    def path(self, name: str) -> str:
        return quote(f"{self.base_path}{name}", safe="/~")

    def url(self, name: str, query: Sequence[tuple[str, str]] = ()) -> str:
        base = f"{self.scheme}://{self.host}{self.path(name)}"
        if not query:
            return base
        return f"{base}?{_canonical_query(query)}"


def _endpoint_host(scheme: str, hostname: str, port: int | None) -> str:
    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _build_target(
    *,
    bucket: str,
    region: str,
    endpoint: str | None,
    path_style: bool | None,
    dualstack: bool,
) -> _Target:
    _check_bucket(bucket)
    use_path_style = path_style if path_style is not None else (endpoint is not None)
    if endpoint is not None:
        parts = urlsplit(endpoint)
        scheme = parts.scheme
        host = _endpoint_host(scheme, parts.hostname or "", parts.port)
        prefix = _normalize_endpoint_path(parts.path)
    else:
        scheme = "https"
        infix = ".dualstack" if dualstack else ""
        host = f"s3{infix}.{region}.amazonaws.com"
        prefix = ""
        if "." in bucket:
            use_path_style = True
    if use_path_style:
        return _Target(scheme, host, f"{prefix}/{bucket}/")
    return _Target(scheme, f"{bucket}.{host}", f"{prefix}/")


def _service_target(
    *,
    region: str,
    endpoint: str | None,
    dualstack: bool,
) -> _Target:
    if endpoint is not None:
        parts = urlsplit(endpoint)
        scheme = parts.scheme
        host = _endpoint_host(scheme, parts.hostname or "", parts.port)
        prefix = _normalize_endpoint_path(parts.path)
        return _Target(scheme, host, f"{prefix}/")
    infix = ".dualstack" if dualstack else ""
    return _Target("https", f"s3{infix}.{region}.amazonaws.com", "/")


_POST_FIELD_KEYS: dict[
    Literal["title", "lower"], tuple[str, str, str, str, str, str]
] = {
    "title": (
        "X-Amz-Algorithm",
        "X-Amz-Credential",
        "X-Amz-Date",
        "X-Amz-Security-Token",
        "Policy",
        "X-Amz-Signature",
    ),
    "lower": (
        "x-amz-algorithm",
        "x-amz-credential",
        "x-amz-date",
        "x-amz-security-token",
        "policy",
        "x-amz-signature",
    ),
}


@dataclass(frozen=True, slots=True)
class _PostPolicy:
    """Optional policy conditions, form fields, and field-name casing."""

    conditions: Sequence[object] = ()
    fields: Mapping[str, str] | None = None
    field_casing: Literal["title", "lower"] = "title"


@dataclass(frozen=True, slots=True)
class _Signer:
    access_key: Secret
    secret_key: Secret
    region: str
    token: Secret | None = None
    service: str = SERVICE

    def _signing_key(self, day: str) -> bytes:
        key = _hmac(b"AWS4" + self.secret_key.reveal().encode(), day)
        for part in (self.region, self.service, "aws4_request"):
            key = _hmac(key, part)
        return key

    def _scope(self, day: str) -> str:
        return f"{day}/{self.region}/{self.service}/aws4_request"

    def signature(
        self,
        method: str,
        path: str,
        query: Sequence[tuple[str, str]],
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
        query: Sequence[tuple[str, str]] = (),
    ) -> dict[str, str]:
        """Return request headers with ``authorization`` and ``x-amz-*``."""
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
            method, target.path(name), query, signed, payload_hash, stamp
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
        query: Sequence[tuple[str, str]] = (),
    ) -> str:
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        signed = {**headers, "host": target.host}
        _, names = _canonical_headers(signed)
        credential = f"{self.access_key.reveal()}/{self._scope(stamp[:8])}"
        all_query: list[tuple[str, str]] = [
            *query,
            ("X-Amz-Algorithm", ALGORITHM),
            ("X-Amz-Credential", credential),
            ("X-Amz-Date", stamp),
            ("X-Amz-Expires", str(expires)),
            ("X-Amz-SignedHeaders", names),
        ]
        if self.token is not None:
            all_query.append(("X-Amz-Security-Token", self.token.reveal()))
        signature = self.signature(
            method, target.path(name), all_query, signed, UNSIGNED, stamp
        )
        all_query.append(("X-Amz-Signature", signature))
        return target.url(name, all_query)

    def presign_post(
        self,
        target: _Target,
        bucket: str,
        key_path: str,
        expires: int,
        now: datetime,
        *,
        policy: _PostPolicy | None = None,
    ) -> tuple[str, dict[str, str]]:
        spec = policy or _PostPolicy()
        day = now.strftime("%Y%m%d")
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        credential = f"{self.access_key.reveal()}/{self._scope(day)}"
        expiration = (now + timedelta(seconds=expires)).strftime("%Y-%m-%dT%H:%M:%SZ")
        k_alg, k_cred, k_date, k_tok, k_policy, k_sig = _POST_FIELD_KEYS[
            spec.field_casing
        ]
        post_fields: dict[str, str] = {
            "key": key_path,
            k_alg: ALGORITHM,
            k_cred: credential,
            k_date: stamp,
        }
        if self.token is not None:
            post_fields[k_tok] = self.token.reveal()
        if spec.fields:
            post_fields.update(spec.fields)
        policy_conditions: list[object] = [
            {"bucket": bucket},
            {"key": key_path},
            {"x-amz-algorithm": ALGORITHM},
            {"x-amz-credential": credential},
            {"x-amz-date": stamp},
        ]
        if self.token is not None:
            policy_conditions.append({"x-amz-security-token": self.token.reveal()})
        if spec.fields:
            for name, value in spec.fields.items():
                policy_conditions.append({name: value})
        policy_conditions.extend(spec.conditions)
        policy_json = json.dumps(
            {"expiration": expiration, "conditions": policy_conditions},
            separators=(",", ":"),
        )
        policy_b64 = base64.b64encode(policy_json.encode()).decode()
        signature = core.hmac_sha256_hex(self._signing_key(day), policy_b64.encode())
        post_fields[k_policy] = policy_b64
        post_fields[k_sig] = signature
        return target.url(""), post_fields
