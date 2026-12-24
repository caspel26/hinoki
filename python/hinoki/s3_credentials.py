"""Refreshable, lazy credential providers for S3 and STS."""

from __future__ import annotations

import asyncio
import configparser
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict, Unpack
from urllib.parse import quote, urlencode, urlsplit

from hinoki.core import HTTPClientError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.s3_signing import _endpoint_host, _Signer, _Target
from hinoki.s3_types import (
    _parse_iso_dt,
    _parse_xml,
    _validate_secret,
    _validate_token_secret,
    _xml_dict,
    _xml_str,
)
from hinoki.settings import MetricsSettings
from hinoki.storage import StorageAccessDenied, StorageUnavailable

IMDS_DEFAULT_ENDPOINT = "http://169.254.169.254"
ECS_LINK_LOCAL = "http://169.254.170.2"
IMDS_TTL_SECONDS = "21600"
DEFAULT_REFRESH_MARGIN = 60
HTTP_OK_LIMIT = 300
MAX_TOKEN_FILE_BYTES = 64 * 1024
MAX_CREDENTIAL_RESPONSE_BYTES = 1024 * 1024
CONTAINER_LINK_LOCAL_HOSTS = frozenset(
    {"169.254.170.2", "169.254.170.23", "fd00:ec2::23"}
)
_ENV_CRED_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_ACCESS_KEY_ID_FILE",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SECRET_ACCESS_KEY_FILE",
)
_PROFILE_CRED_KEYS = ("role_arn", "aws_access_key_id", "aws_secret_access_key")
_MAX_PROFILE_CHAIN_DEPTH = 16


class _CredentialsNotConfigured(StorageAccessDenied):
    """Raised when a provider has no configuration and the chain may advance."""


@dataclass(frozen=True, slots=True)
class Credentials:
    """AWS credentials with redacted secrets and optional expiration."""

    access_key_id: Secret
    secret_access_key: Secret
    session_token: Secret | None = None
    expires_at: datetime | None = None

    def is_expired(
        self,
        *,
        now: datetime | None = None,
        margin_seconds: int = DEFAULT_REFRESH_MARGIN,
    ) -> bool:
        if self.expires_at is None:
            return False
        current = datetime.now(UTC) if now is None else now
        return current + timedelta(seconds=margin_seconds) >= self.expires_at


def _read_secret_file(path: str, *, allow_spaces: bool = False) -> Secret | None:
    file_path = Path(path)
    if not file_path.is_file():
        return None
    try:
        raw = file_path.read_bytes()[:MAX_TOKEN_FILE_BYTES].decode(
            "utf-8", errors="strict"
        )
        value = raw.strip()
        if not value:
            return None
        secret = Secret(value)
        if allow_spaces:
            _validate_token_secret(secret, "credential_file")
        else:
            _validate_secret(secret, "credential_file")
    except (OSError, UnicodeDecodeError, ValueError):
        raise StorageAccessDenied from None
    return secret


def _env_secret(
    env: Mapping[str, str], name: str, *, allow_spaces: bool = False
) -> Secret | None:
    direct = env.get(name, "").strip()
    if direct:
        secret = Secret(direct)
        try:
            if allow_spaces:
                _validate_token_secret(secret, name)
            else:
                _validate_secret(secret, name)
        except ValueError:
            raise StorageAccessDenied from None
        return secret
    file_var = env.get(f"{name}_FILE", "").strip()
    if file_var:
        return _read_secret_file(file_var, allow_spaces=allow_spaces)
    return None


def _sts_target(region: str, sts_endpoint: str | None) -> _Target:
    if sts_endpoint is not None:
        parts = urlsplit(sts_endpoint)
        host = _endpoint_host(parts.scheme, parts.hostname or "", parts.port)
        return _Target(parts.scheme, host, "/")
    return _Target("https", f"sts.{region}.amazonaws.com", "/")


def _parse_sts_credentials(body: bytes, wrapper_tag: str) -> Credentials:
    parsed = _parse_xml(body)
    result = _xml_dict(parsed, wrapper_tag)
    creds = _xml_dict(result, "Credentials")
    access = _xml_str(creds, "AccessKeyId")
    secret = _xml_str(creds, "SecretAccessKey")
    token = _xml_str(creds, "SessionToken")
    expiration = _parse_iso_dt(_xml_str(creds, "Expiration"))
    if not access or not secret:
        raise StorageAccessDenied
    return Credentials(
        access_key_id=Secret(access),
        secret_access_key=Secret(secret),
        session_token=Secret(token) if token else None,
        expires_at=expiration,
    )


def _parse_json_credentials(body: bytes) -> Credentials:
    try:
        raw: object = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise StorageAccessDenied from None
    if not isinstance(raw, dict):
        raise StorageAccessDenied
    access = raw.get("AccessKeyId")
    secret = raw.get("SecretAccessKey")
    token = raw.get("Token")
    expiration = raw.get("Expiration")
    if (
        not isinstance(access, str)
        or not isinstance(secret, str)
        or not access
        or not secret
    ):
        raise StorageAccessDenied
    return Credentials(
        access_key_id=Secret(access),
        secret_access_key=Secret(secret),
        session_token=Secret(token) if isinstance(token, str) and token else None,
        expires_at=_parse_iso_dt(expiration) if isinstance(expiration, str) else None,
    )


class CredentialProvider:
    """Base class for lazy, refreshable credential providers."""

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:
        raise NotImplementedError

    def resolve_sync(self) -> Credentials:
        raise StorageUnavailable("storage module is not started")


class StaticCredentialProvider(CredentialProvider):
    """Fixed credentials wrapped in ``Secret``."""

    def __init__(
        self,
        access_key_id: Secret,
        secret_access_key: Secret,
        session_token: Secret | None = None,
    ) -> None:
        self._creds = Credentials(access_key_id, secret_access_key, session_token)

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:  # noqa: ARG002
        return self._creds

    def resolve_sync(self) -> Credentials:
        return self._creds


class EnvCredentialProvider(CredentialProvider):
    """Reads ``AWS_ACCESS_KEY_ID``, ``AWS_SECRET_ACCESS_KEY``, ``AWS_SESSION_TOKEN``."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = env

    def resolve_sync(self) -> Credentials:
        env = os.environ if self._env is None else self._env
        if not any(env.get(var, "").strip() for var in _ENV_CRED_VARS):
            raise _CredentialsNotConfigured
        access = _env_secret(env, "AWS_ACCESS_KEY_ID")
        secret = _env_secret(env, "AWS_SECRET_ACCESS_KEY")
        if access is None or secret is None:
            raise StorageAccessDenied
        token = _env_secret(env, "AWS_SESSION_TOKEN")
        return Credentials(access, secret, token)

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:  # noqa: ARG002
        return self.resolve_sync()


class _CachedProvider(CredentialProvider):
    """Shared lock + expiry cache for network credential providers."""

    def __init__(self, clock: type[datetime] = datetime) -> None:
        self._clock = clock
        self._cached: Credentials | None = None
        self._lock: asyncio.Lock | None = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:
        now = self._clock.now(UTC)
        if self._cached is not None and not self._cached.is_expired(now=now):
            return self._cached
        async with self._get_lock():
            now = self._clock.now(UTC)
            if self._cached is not None and not self._cached.is_expired(now=now):
                return self._cached
            if client is None:
                raise StorageUnavailable("storage module is not started")
            creds = await self._fetch(client)
            self._cached = creds
            return creds

    def resolve_sync(self) -> Credentials:
        if self._cached is not None and not self._cached.is_expired(
            now=self._clock.now(UTC)
        ):
            return self._cached
        raise StorageUnavailable("storage module is not started")

    async def _fetch(self, client: HTTPClient) -> Credentials:
        raise NotImplementedError


class AssumeRoleCredentialProvider(_CachedProvider):
    """Assumes an IAM role via STS ``AssumeRole`` using a source provider."""

    def __init__(
        self,
        source: CredentialProvider,
        role_arn: str,
        *,
        role_session_name: str = "hinoki-s3",
        external_id: str | None = None,
        region: str = "us-east-1",
        sts_endpoint: str | None = None,
        clock: type[datetime] = datetime,
    ) -> None:
        super().__init__(clock=clock)
        self._source = source
        self._role_arn = role_arn
        self._session_name = role_session_name
        self._external_id = external_id
        self._region = region
        self._sts_endpoint = sts_endpoint

    async def _fetch(self, client: HTTPClient) -> Credentials:
        base = await self._source.aresolve(client)
        params: dict[str, str] = {
            "Action": "AssumeRole",
            "Version": "2011-06-15",
            "RoleArn": self._role_arn,
            "RoleSessionName": self._session_name,
        }
        if self._external_id:
            params["ExternalId"] = self._external_id
        body = urlencode(params).encode()
        target = _sts_target(self._region, self._sts_endpoint)
        signer = _Signer(
            base.access_key_id,
            base.secret_access_key,
            self._region,
            base.session_token,
            service="sts",
        )
        headers = signer.sign_headers(
            "POST",
            target,
            "",
            {"content-type": "application/x-www-form-urlencoded"},
            body,
            self._clock.now(UTC),
        )
        try:
            reply = await client.apost(
                target.url(""),
                headers=headers,
                data=body,
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
        except HTTPClientError:
            raise StorageUnavailable from None
        if reply.status >= HTTP_OK_LIMIT:
            raise StorageAccessDenied
        return _parse_sts_credentials(reply.body, "AssumeRoleResult")


class WebIdentityCredentialProvider(_CachedProvider):
    """Exchanges an OIDC web identity token file via STS."""

    def __init__(
        self,
        role_arn: str,
        token_file: Path,
        *,
        role_session_name: str = "hinoki-s3",
        region: str = "us-east-1",
        sts_endpoint: str | None = None,
        clock: type[datetime] = datetime,
    ) -> None:
        super().__init__(clock=clock)
        self._role_arn = role_arn
        self._token_file = token_file
        self._session_name = role_session_name
        self._region = region
        self._sts_endpoint = sts_endpoint

    async def _fetch(self, client: HTTPClient) -> Credentials:
        token = _read_secret_file(str(self._token_file))
        if token is None:
            raise StorageAccessDenied
        body = urlencode(
            {
                "Action": "AssumeRoleWithWebIdentity",
                "Version": "2011-06-15",
                "RoleArn": self._role_arn,
                "RoleSessionName": self._session_name,
                "WebIdentityToken": token.reveal(),
            }
        ).encode()
        target = _sts_target(self._region, self._sts_endpoint)
        try:
            reply = await client.apost(
                target.url(""),
                headers={"content-type": "application/x-www-form-urlencoded"},
                data=body,
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
        except HTTPClientError:
            raise StorageUnavailable from None
        if reply.status >= HTTP_OK_LIMIT:
            raise StorageAccessDenied
        return _parse_sts_credentials(reply.body, "AssumeRoleWithWebIdentityResult")


class ProfileCredentialProvider(CredentialProvider):
    """Reads AWS shared credentials/config profile files lazily."""

    def __init__(
        self,
        *,
        profile: str | None = None,
        credentials_file: Path | None = None,
        config_file: Path | None = None,
        env: Mapping[str, str] | None = None,
        sts_endpoint: str | None = None,
        clock: type[datetime] = datetime,
    ) -> None:
        self._profile = profile
        self._credentials_file = credentials_file
        self._config_file = config_file
        self._env = env
        self._sts_endpoint = sts_endpoint
        self._clock = clock
        self._assumed: AssumeRoleCredentialProvider | None = None
        self._seen_profiles: frozenset[str] = frozenset()

    def _is_explicit(self) -> bool:
        env = os.environ if self._env is None else self._env
        return bool(self._profile or env.get("AWS_PROFILE", "").strip())

    def _paths(self) -> tuple[str, Path, Path]:
        env = os.environ if self._env is None else self._env
        profile = self._profile or env.get("AWS_PROFILE") or "default"
        creds = (
            self._credentials_file
            or Path(
                env.get("AWS_SHARED_CREDENTIALS_FILE", "~/.aws/credentials")
            ).expanduser()
        )
        cfg = (
            self._config_file
            or Path(env.get("AWS_CONFIG_FILE", "~/.aws/config")).expanduser()
        )
        return profile, creds, cfg

    def _has_explicit_paths(self) -> bool:
        env = os.environ if self._env is None else self._env
        return bool(
            self._credentials_file is not None
            or self._config_file is not None
            or env.get("AWS_SHARED_CREDENTIALS_FILE", "").strip()
            or env.get("AWS_CONFIG_FILE", "").strip()
        )

    def _can_read_file(self, path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            if self._is_explicit() or self._has_explicit_paths():
                raise StorageAccessDenied from None
            return False

    def _read_profile(
        self, profile: str, creds_path: Path, cfg_path: Path
    ) -> dict[str, str]:
        data: dict[str, str] = {}
        has_cfg = self._can_read_file(cfg_path)
        has_creds = self._can_read_file(creds_path)
        try:
            if has_cfg:
                cfg = configparser.ConfigParser(interpolation=None)
                cfg.read(cfg_path, encoding="utf-8")
                section = profile if profile == "default" else f"profile {profile}"
                if cfg.has_section(section):
                    data.update(cfg.items(section))
            if has_creds:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(creds_path, encoding="utf-8")
                if cp.has_section(profile):
                    data.update(cp.items(profile))
        except (OSError, UnicodeDecodeError, configparser.Error):
            raise StorageAccessDenied from None
        return data

    def _static_from_section(self, section: Mapping[str, str]) -> Credentials:
        access = section.get("aws_access_key_id", "").strip()
        secret = section.get("aws_secret_access_key", "").strip()
        if not access or not secret:
            raise StorageAccessDenied
        token = section.get("aws_session_token", "").strip()
        return Credentials(
            Secret(access),
            Secret(secret),
            Secret(token) if token else None,
        )

    def _section_or_unconfigured(
        self, profile: str, creds_path: Path, cfg_path: Path
    ) -> dict[str, str]:
        section = self._read_profile(profile, creds_path, cfg_path)
        has_creds = any(section.get(key, "").strip() for key in _PROFILE_CRED_KEYS)
        if not has_creds:
            if not self._is_explicit():
                raise _CredentialsNotConfigured
            raise StorageAccessDenied
        return section

    def resolve_sync(self) -> Credentials:
        profile, creds_path, cfg_path = self._paths()
        section = self._section_or_unconfigured(profile, creds_path, cfg_path)
        if section.get("role_arn", "").strip():
            if self._assumed is not None:
                return self._assumed.resolve_sync()
            raise StorageUnavailable("storage module is not started")
        return self._static_from_section(section)

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:
        profile, creds_path, cfg_path = self._paths()
        section = self._section_or_unconfigured(profile, creds_path, cfg_path)
        role_arn = section.get("role_arn", "").strip()
        if not role_arn:
            return self._static_from_section(section)
        if self._assumed is None:
            seen = self._seen_profiles | {profile}
            source_name = section.get("source_profile", "default").strip()
            if (
                not source_name
                or source_name in seen
                or len(seen) >= _MAX_PROFILE_CHAIN_DEPTH
            ):
                raise StorageAccessDenied
            source = ProfileCredentialProvider(
                profile=source_name,
                credentials_file=creds_path,
                config_file=cfg_path,
                env=self._env,
                sts_endpoint=self._sts_endpoint,
                clock=self._clock,
            )
            source._seen_profiles = seen
            self._assumed = AssumeRoleCredentialProvider(
                source,
                role_arn,
                role_session_name=section.get("role_session_name", "hinoki-s3"),
                external_id=section.get("external_id"),
                region=section.get("region", "us-east-1"),
                sts_endpoint=self._sts_endpoint,
                clock=self._clock,
            )
        return await self._assumed.aresolve(client)


class ContainerCredentialProvider(_CachedProvider):
    """ECS task role credentials via relative or full container URI."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        allow_insecure: bool = False,
        clock: type[datetime] = datetime,
    ) -> None:
        super().__init__(clock=clock)
        self._env = env
        self._allow_insecure = allow_insecure

    def _resolve_uri(self, env: Mapping[str, str]) -> str:
        rel = env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "").strip()
        if rel:
            if not rel.startswith("/"):
                rel = f"/{rel}"
            return f"{ECS_LINK_LOCAL}{rel}"
        full = env.get("AWS_CONTAINER_CREDENTIALS_FULL_URI", "").strip()
        if not full:
            raise _CredentialsNotConfigured
        parts = urlsplit(full)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise StorageAccessDenied
        if (
            parts.scheme == "http"
            and not self._allow_insecure
            and not MetricsSettings.on_loopback(parts.hostname)
            and parts.hostname.lower() not in CONTAINER_LINK_LOCAL_HOSTS
        ):
            raise StorageAccessDenied
        return full

    async def _fetch(self, client: HTTPClient) -> Credentials:
        env = os.environ if self._env is None else self._env
        uri = self._resolve_uri(env)
        headers: dict[str, str] = {}
        auth = _env_secret(env, "AWS_CONTAINER_AUTHORIZATION_TOKEN", allow_spaces=True)
        if auth is not None:
            headers["authorization"] = auth.reveal()
        try:
            reply = await client.aget(
                uri,
                headers=headers,
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
        except HTTPClientError:
            raise StorageUnavailable from None
        if reply.status >= HTTP_OK_LIMIT:
            raise StorageAccessDenied
        return _parse_json_credentials(reply.body)


class IMDSv2CredentialProvider(_CachedProvider):
    """EC2 Instance Metadata Service v2 (session token + IAM role credentials)."""

    def __init__(
        self,
        *,
        endpoint: str = IMDS_DEFAULT_ENDPOINT,
        env: Mapping[str, str] | None = None,
        clock: type[datetime] = datetime,
    ) -> None:
        super().__init__(clock=clock)
        self._endpoint = endpoint.rstrip("/")
        self._env = env

    def resolve_sync(self) -> Credentials:
        env = os.environ if self._env is None else self._env
        if env.get("AWS_EC2_METADATA_DISABLED", "").lower() == "true":
            raise _CredentialsNotConfigured
        return super().resolve_sync()

    async def _fetch(self, client: HTTPClient) -> Credentials:
        env = os.environ if self._env is None else self._env
        if env.get("AWS_EC2_METADATA_DISABLED", "").lower() == "true":
            raise _CredentialsNotConfigured
        try:
            tok_reply = await client.aput(
                f"{self._endpoint}/latest/api/token",
                headers={"x-aws-ec2-metadata-token-ttl-seconds": IMDS_TTL_SECONDS},
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
            if tok_reply.status >= HTTP_OK_LIMIT or not tok_reply.body:
                raise StorageAccessDenied
            token = tok_reply.body.decode("utf-8").strip()
            headers = {"x-aws-ec2-metadata-token": token}
            role_reply = await client.aget(
                f"{self._endpoint}/latest/meta-data/iam/security-credentials/",
                headers=headers,
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
            if role_reply.status >= HTTP_OK_LIMIT or not role_reply.body:
                raise StorageAccessDenied
            role = role_reply.body.decode("utf-8").splitlines()[0].strip()
            cred_url = (
                f"{self._endpoint}/latest/meta-data/iam/security-credentials/"
                f"{quote(role, safe='')}"
            )
            cred_reply = await client.aget(
                cred_url,
                headers=headers,
                max_response_bytes=MAX_CREDENTIAL_RESPONSE_BYTES,
            )
        except HTTPClientError:
            raise StorageUnavailable from None
        if cred_reply.status >= HTTP_OK_LIMIT:
            raise StorageAccessDenied
        return _parse_json_credentials(cred_reply.body)


class ChainOptions(TypedDict, total=False):
    """Configuration options for ``DefaultCredentialChain``."""

    static: StaticCredentialProvider | None
    env: Mapping[str, str] | None
    profile: str | None
    role_arn: str | None
    role_session_name: str | None
    external_id: str | None
    sts_endpoint: str | None
    region: str
    use_imds: bool
    imds_endpoint: str
    allow_insecure: bool
    clock: type[datetime]


class DefaultCredentialChain(CredentialProvider):
    """Ordered AWS credential chain (static, env, OIDC, profile, ECS, IMDSv2)."""

    def __init__(self, **options: Unpack[ChainOptions]) -> None:
        self._env = options.get("env")
        self._region = options.get("region", "us-east-1")
        self._sts_endpoint = options.get("sts_endpoint")
        self._clock = options.get("clock", datetime)
        self._providers = self._build_providers(options)
        self._active: CredentialProvider | None = None

    def _build_providers(self, options: ChainOptions) -> tuple[CredentialProvider, ...]:
        env = os.environ if self._env is None else self._env
        items: list[CredentialProvider] = []
        if static := options.get("static"):
            items.append(static)
        items.append(EnvCredentialProvider(env=self._env))
        web_token = env.get("AWS_WEB_IDENTITY_TOKEN_FILE", "").strip()
        web_role = env.get("AWS_ROLE_ARN", "").strip()
        if web_token and web_role:
            items.append(
                WebIdentityCredentialProvider(
                    web_role,
                    Path(web_token),
                    role_session_name=env.get("AWS_ROLE_SESSION_NAME", "hinoki-s3"),
                    region=self._region,
                    sts_endpoint=self._sts_endpoint,
                    clock=self._clock,
                )
            )
        items.append(
            ProfileCredentialProvider(
                profile=options.get("profile"),
                env=self._env,
                sts_endpoint=self._sts_endpoint,
                clock=self._clock,
            )
        )
        if env.get("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI") or env.get(
            "AWS_CONTAINER_CREDENTIALS_FULL_URI"
        ):
            items.append(
                ContainerCredentialProvider(
                    env=self._env,
                    allow_insecure=options.get("allow_insecure", False),
                    clock=self._clock,
                )
            )
        if options.get("use_imds", True):
            items.append(
                IMDSv2CredentialProvider(
                    endpoint=options.get("imds_endpoint", IMDS_DEFAULT_ENDPOINT),
                    env=self._env,
                    clock=self._clock,
                )
            )
        if role_arn := options.get("role_arn"):
            base_opts: ChainOptions = {
                "static": options.get("static"),
                "env": self._env,
                "profile": options.get("profile"),
                "sts_endpoint": self._sts_endpoint,
                "region": self._region,
                "use_imds": options.get("use_imds", True),
                "imds_endpoint": options.get("imds_endpoint", IMDS_DEFAULT_ENDPOINT),
                "allow_insecure": options.get("allow_insecure", False),
                "clock": self._clock,
            }
            return (
                AssumeRoleCredentialProvider(
                    DefaultCredentialChain(**base_opts),
                    role_arn,
                    role_session_name=options.get("role_session_name") or "hinoki-s3",
                    external_id=options.get("external_id"),
                    region=self._region,
                    sts_endpoint=self._sts_endpoint,
                    clock=self._clock,
                ),
            )
        return tuple(items)

    def resolve_sync(self) -> Credentials:
        if self._active is not None:
            return self._active.resolve_sync()
        for provider in self._providers:
            try:
                creds = provider.resolve_sync()
                self._active = provider
                return creds
            except _CredentialsNotConfigured:
                continue
        raise StorageAccessDenied

    async def aresolve(self, client: HTTPClient | None = None) -> Credentials:
        if self._active is not None:
            return await self._active.aresolve(client)
        for provider in self._providers:
            try:
                creds = await provider.aresolve(client)
                self._active = provider
                return creds
            except _CredentialsNotConfigured:
                continue
        raise StorageAccessDenied
