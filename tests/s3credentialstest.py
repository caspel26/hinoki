"""Credential providers: static, env, profile, container, IMDSv2, STS and chain."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Self

import pytest

from hinoki.core import ClientTimeoutError
from hinoki.fields import Secret
from hinoki.http.clients import HTTPClient
from hinoki.s3 import (
    AssumeRoleCredentialProvider,
    ContainerCredentialProvider,
    Credentials,
    DefaultCredentialChain,
    EnvCredentialProvider,
    IMDSv2CredentialProvider,
    ProfileCredentialProvider,
    S3FileStorage,
    S3Settings,
    StaticCredentialProvider,
    WebIdentityCredentialProvider,
)
from hinoki.storage import StorageAccessDenied, StorageUnavailable

ACCESS = "AKIATESTSYNTHETIC00"
SECRET = "synthetic-secret-access-key-value"
TOKEN = "synthetic-session-token-value"


class FixedClock(datetime):
    current: datetime = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls(
            cls.current.year,
            cls.current.month,
            cls.current.day,
            cls.current.hour,
            cls.current.minute,
            cls.current.second,
            tzinfo=UTC,
        )


def _make_asgi(
    handler: Callable[
        [str, str, dict[str, str], bytes], tuple[int, dict[str, str], bytes]
    ],
) -> HTTPClient:
    async def app(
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
                if isinstance(pair, tuple) and len(pair) == 2:
                    headers[pair[0].decode().lower()] = pair[1].decode()
        method = str(scope["method"])
        path = str(scope["path"])
        query = scope.get("query_string", b"")
        if isinstance(query, bytes) and query:
            path = f"{path}?{query.decode()}"
        status, out_headers, payload = handler(method, path, headers, body)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in out_headers.items()],
            }
        )
        await send({"type": "http.response.body", "body": payload})

    return HTTPClient.fake(app=app)


def test_credentials_redaction_and_expiry() -> None:
    creds = Credentials(
        access_key_id=Secret(ACCESS),
        secret_access_key=Secret(SECRET),
        session_token=Secret(TOKEN),
        expires_at=datetime(2026, 12, 14, 12, 5, 0, tzinfo=UTC),
    )
    text = f"{creds!r} {creds}"
    assert ACCESS not in text
    assert SECRET not in text
    assert TOKEN not in text
    assert not creds.is_expired(now=datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC))
    assert creds.is_expired(now=datetime(2026, 12, 14, 12, 4, 30, tzinfo=UTC))


async def test_static_provider() -> None:
    provider = StaticCredentialProvider(Secret(ACCESS), Secret(SECRET), Secret(TOKEN))
    creds = await provider.aresolve()
    assert creds.access_key_id.reveal() == ACCESS
    assert creds.secret_access_key.reveal() == SECRET
    assert creds.session_token is not None
    assert creds.session_token.reveal() == TOKEN
    assert provider.resolve_sync().access_key_id.reveal() == ACCESS


async def test_env_provider_and_file_vars(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret"
    secret_file.write_text(f"{SECRET}\n")
    token_file = tmp_path / "token"
    token_file.write_text(f"{TOKEN}\n")
    provider = EnvCredentialProvider(
        env={
            "AWS_ACCESS_KEY_ID": ACCESS,
            "AWS_SECRET_ACCESS_KEY_FILE": str(secret_file),
            "AWS_SESSION_TOKEN_FILE": str(token_file),
        }
    )
    creds = await provider.aresolve()
    assert creds.access_key_id.reveal() == ACCESS
    assert creds.secret_access_key.reveal() == SECRET
    assert creds.session_token is not None
    assert creds.session_token.reveal() == TOKEN

    empty = EnvCredentialProvider(env={})
    with pytest.raises(StorageAccessDenied):
        await empty.aresolve()


async def test_profile_provider_credentials_and_assume_role(tmp_path: Path) -> None:
    creds_file = tmp_path / "credentials"
    creds_file.write_text(
        f"[default]\naws_access_key_id = {ACCESS}\naws_secret_access_key = {SECRET}\n"
        f"[dev]\naws_access_key_id = AKIASECOND000000000\n"
        f"aws_secret_access_key = second-secret\naws_session_token = {TOKEN}\n"
    )
    config_file = tmp_path / "config"
    config_file.write_text(
        "[profile assumed]\n"
        "role_arn = arn:aws:iam::123456789012:role/demo\n"
        "source_profile = default\n"
        "region = eu-west-1\n"
    )
    dev = ProfileCredentialProvider(
        profile="dev",
        credentials_file=creds_file,
        config_file=config_file,
    )
    resolved = await dev.aresolve()
    assert resolved.access_key_id.reveal() == "AKIASECOND000000000"
    assert resolved.session_token is not None
    assert resolved.session_token.reveal() == TOKEN

    sts_calls: list[bytes] = []

    def sts_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        sts_calls.append(body)
        assert method == "POST"
        assert "authorization" in headers
        xml = (
            b"<AssumeRoleResponse><AssumeRoleResult><Credentials>"
            b"<AccessKeyId>AKIAROLETEMP00000000</AccessKeyId>"
            b"<SecretAccessKey>role-temp-secret</SecretAccessKey>"
            b"<SessionToken>role-temp-token</SessionToken>"
            b"<Expiration>2026-12-14T13:00:00Z</Expiration>"
            b"</Credentials></AssumeRoleResult></AssumeRoleResponse>"
        )
        return 200, {"content-type": "application/xml"}, xml

    client = _make_asgi(sts_handler)
    assumed = ProfileCredentialProvider(
        profile="assumed",
        credentials_file=creds_file,
        config_file=config_file,
        sts_endpoint="https://sts.eu-west-1.amazonaws.com",
        clock=FixedClock,
    )
    role_creds = await assumed.aresolve(client)
    assert role_creds.access_key_id.reveal() == "AKIAROLETEMP00000000"
    assert role_creds.secret_access_key.reveal() == "role-temp-secret"
    assert len(sts_calls) == 1
    assert b"Action=AssumeRole" in sts_calls[0]


async def test_container_credential_provider(tmp_path: Path) -> None:
    token_file = tmp_path / "ecs_token"
    token_file.write_text("ecs-auth-secret\n")
    seen_auth: list[str] = []

    def ecs_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        seen_auth.append(headers.get("authorization", ""))
        payload = json.dumps(
            {
                "AccessKeyId": "AKIAECS0000000000000",
                "SecretAccessKey": "ecs-secret-value",
                "Token": "ecs-session-token",
                "Expiration": "2026-12-14T13:00:00Z",
            }
        ).encode()
        return 200, {"content-type": "application/json"}, payload

    client = _make_asgi(ecs_handler)
    provider = ContainerCredentialProvider(
        env={
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/abc",
            "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": str(token_file),
        },
        clock=FixedClock,
    )
    creds = await provider.aresolve(client)
    assert creds.access_key_id.reveal() == "AKIAECS0000000000000"
    assert creds.session_token is not None
    assert creds.session_token.reveal() == "ecs-session-token"
    assert seen_auth == ["ecs-auth-secret"]

    bad_full = ContainerCredentialProvider(
        env={"AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://example.com/creds"}
    )
    with pytest.raises(StorageAccessDenied):
        await bad_full.aresolve(client)


async def test_imdsv2_credential_provider_and_refresh() -> None:
    calls: list[tuple[str, str, str]] = []
    version = 1

    def imds_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        calls.append((method, path, headers.get("x-aws-ec2-metadata-token", "")))
        if method == "PUT" and path == "/latest/api/token":
            assert headers.get("x-aws-ec2-metadata-token-ttl-seconds") == "21600"
            return 200, {}, b"imds-token-123"
        if path == "/latest/meta-data/iam/security-credentials/":
            assert headers.get("x-aws-ec2-metadata-token") == "imds-token-123"
            return 200, {}, b"my-ec2-role"
        if path == "/latest/meta-data/iam/security-credentials/my-ec2-role":
            exp = (FixedClock.current + timedelta(minutes=10)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            payload = json.dumps(
                {
                    "AccessKeyId": f"AKIAIMDS{version:012d}",
                    "SecretAccessKey": f"imds-secret-{version}",
                    "Token": f"imds-session-{version}",
                    "Expiration": exp,
                }
            ).encode()
            return 200, {"content-type": "application/json"}, payload
        return 404, {}, b""

    client = _make_asgi(imds_handler)
    FixedClock.current = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
    provider = IMDSv2CredentialProvider(clock=FixedClock)

    c1, c2 = await asyncio.gather(provider.aresolve(client), provider.aresolve(client))
    assert c1.access_key_id.reveal() == "AKIAIMDS000000000001"
    assert c2.access_key_id.reveal() == "AKIAIMDS000000000001"
    assert len([c for c in calls if c[0] == "PUT"]) == 1

    # Advance clock past refresh window (within 60s of expiry)
    version = 2
    FixedClock.current = FixedClock.current + timedelta(minutes=9, seconds=30)
    c3 = await provider.aresolve(client)
    assert c3.access_key_id.reveal() == "AKIAIMDS000000000002"

    disabled = IMDSv2CredentialProvider(env={"AWS_EC2_METADATA_DISABLED": "true"})
    with pytest.raises(StorageAccessDenied):
        await disabled.aresolve(client)


async def test_web_identity_and_assume_role_providers(tmp_path: Path) -> None:
    jwt_file = tmp_path / "web_token"
    jwt_file.write_text("eyJhbGciOiJSUzI1NiJ9.payload.sig\n")

    def sts_handler(
        method: str, path: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        if b"Action=AssumeRoleWithWebIdentity" in body:
            assert b"WebIdentityToken=eyJhbGciOiJSUzI1NiJ9.payload.sig" in body
            xml = (
                b"<AssumeRoleWithWebIdentityResponse>"
                b"<AssumeRoleWithWebIdentityResult><Credentials>"
                b"<AccessKeyId>AKIAWEBID00000000000</AccessKeyId>"
                b"<SecretAccessKey>web-id-secret</SecretAccessKey>"
                b"<SessionToken>web-id-token</SessionToken>"
                b"<Expiration>2026-12-14T13:00:00Z</Expiration>"
                b"</Credentials></AssumeRoleWithWebIdentityResult>"
                b"</AssumeRoleWithWebIdentityResponse>"
            )
            return 200, {"content-type": "application/xml"}, xml
        if b"Action=AssumeRole" in body:
            xml = (
                b"<AssumeRoleResponse><AssumeRoleResult><Credentials>"
                b"<AccessKeyId>AKIAASSUMED000000000</AccessKeyId>"
                b"<SecretAccessKey>assumed-secret</SecretAccessKey>"
                b"<SessionToken>assumed-token</SessionToken>"
                b"<Expiration>2026-12-14T13:00:00Z</Expiration>"
                b"</Credentials></AssumeRoleResult></AssumeRoleResponse>"
            )
            return 200, {"content-type": "application/xml"}, xml
        return 400, {}, b""

    client = _make_asgi(sts_handler)
    web_id = WebIdentityCredentialProvider(
        role_arn="arn:aws:iam::123456789012:role/web",
        token_file=jwt_file,
        role_session_name="hinoki-test",
        sts_endpoint="https://sts.us-east-1.amazonaws.com",
        clock=FixedClock,
    )
    c_web = await web_id.aresolve(client)
    assert c_web.access_key_id.reveal() == "AKIAWEBID00000000000"

    assume = AssumeRoleCredentialProvider(
        source=StaticCredentialProvider(Secret(ACCESS), Secret(SECRET)),
        role_arn="arn:aws:iam::123456789012:role/app",
        external_id="ext-123",
        sts_endpoint="https://sts.us-east-1.amazonaws.com",
        clock=FixedClock,
    )
    c_assumed = await assume.aresolve(client)
    assert c_assumed.access_key_id.reveal() == "AKIAASSUMED000000000"


async def test_default_credential_chain_and_storage_without_static_keys() -> None:
    chain = DefaultCredentialChain(
        env={
            "AWS_ACCESS_KEY_ID": ACCESS,
            "AWS_SECRET_ACCESS_KEY": SECRET,
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )
    creds = await chain.aresolve()
    assert creds.access_key_id.reveal() == ACCESS

    # S3Settings works without static credentials and S3FileStorage resolves lazily
    settings = S3Settings(bucket="photos", endpoint="http://127.0.0.1:9000")
    storage = S3FileStorage(settings, credential_provider=chain)
    with pytest.raises(StorageUnavailable):
        await storage.aread("a/b")
    get = storage.presign_get("a/b", expires=60)
    assert "X-Amz-Signature=" in get.url


def _make_imds_and_timeout_client(log: list[str]) -> HTTPClient:
    async def app(
        scope: Mapping[str, object],
        receive: Callable[[], Awaitable[Mapping[str, object]]],
        send: Callable[[Mapping[str, object]], Awaitable[None]],
    ) -> None:
        while (await receive()).get("more_body"):
            pass
        method = str(scope["method"])
        path = str(scope["path"])
        if method == "POST":
            log.append("STS")
            raise ClientTimeoutError("sts timeout")
        if path.startswith("/v2/credentials"):
            log.append("ECS")
            raise ClientTimeoutError("ecs timeout")
        log.append("IMDS")
        if method == "PUT":
            body = b"imds-tok"
        elif path.endswith("/"):
            body = b"node-role"
        else:
            body = json.dumps(
                {
                    "AccessKeyId": "AKIANODEROLE00000000",
                    "SecretAccessKey": "node-secret",
                    "Token": "node-tok",
                    "Expiration": "2099-01-01T00:00:00Z",
                }
            ).encode()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": body})

    return HTTPClient.fake(app=app)


async def test_default_credential_chain_propagates_configured_provider_failure(
    tmp_path: Path,
) -> None:
    token_file = tmp_path / "web-token"
    token_file.write_text("jwt-token")
    missing = str(tmp_path / "missing")

    # WebIdentity STS timeout must propagate and never fall back to IMDSv2.
    log: list[str] = []
    client = _make_imds_and_timeout_client(log)
    web_chain = DefaultCredentialChain(
        env={
            "AWS_WEB_IDENTITY_TOKEN_FILE": str(token_file),
            "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/pod",
            "AWS_SHARED_CREDENTIALS_FILE": missing,
            "AWS_CONFIG_FILE": missing,
        },
        use_imds=True,
        clock=FixedClock,
    )
    with pytest.raises(StorageUnavailable):
        await web_chain.aresolve(client)
    assert log == ["STS"]
    assert web_chain._active is None

    # Container credentials failure must propagate and never fall back to IMDSv2.
    log.clear()
    ecs_chain = DefaultCredentialChain(
        env={
            "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/abc",
            "AWS_SHARED_CREDENTIALS_FILE": missing,
            "AWS_CONFIG_FILE": missing,
        },
        use_imds=True,
        clock=FixedClock,
    )
    with pytest.raises(StorageUnavailable):
        await ecs_chain.aresolve(client)
    assert log == ["ECS"]

    # Explicit profile missing must propagate and never fall back to IMDSv2.
    log.clear()
    profile_chain = DefaultCredentialChain(
        profile="missing-profile",
        env={
            "AWS_SHARED_CREDENTIALS_FILE": missing,
            "AWS_CONFIG_FILE": missing,
        },
        use_imds=True,
        clock=FixedClock,
    )
    with pytest.raises(StorageAccessDenied):
        await profile_chain.aresolve(client)
    assert log == []

    # Unconfigured env + region-only default config still falls through to IMDSv2.
    log.clear()
    region_cfg = tmp_path / "region-config"
    region_cfg.write_text("[default]\nregion = eu-west-1\n")
    imds_chain = DefaultCredentialChain(
        env={
            "AWS_SHARED_CREDENTIALS_FILE": missing,
            "AWS_CONFIG_FILE": str(region_cfg),
        },
        use_imds=True,
        clock=FixedClock,
    )
    creds = await imds_chain.aresolve(client)
    assert creds.access_key_id.reveal() == "AKIANODEROLE00000000"
    assert "IMDS" in log


async def test_profile_provider_rejects_self_and_cyclic_source_profile(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "config"
    cfg.write_text(
        "[default]\n"
        "role_arn = arn:aws:iam::123456789012:role/self-default\n"
        "[profile selfref]\n"
        "role_arn = arn:aws:iam::123456789012:role/a\n"
        "source_profile = selfref\n"
        "[profile cyc-a]\n"
        "role_arn = arn:aws:iam::123456789012:role/a\n"
        "source_profile = cyc-b\n"
        "[profile cyc-b]\n"
        "role_arn = arn:aws:iam::123456789012:role/b\n"
        "source_profile = cyc-a\n"
    )
    client = _make_asgi(lambda *_: (200, {}, b""))
    for name in ("default", "selfref", "cyc-a"):
        provider = ProfileCredentialProvider(
            profile=name,
            credentials_file=tmp_path / "none",
            config_file=cfg,
            env={},
            clock=FixedClock,
        )
        with pytest.raises(StorageAccessDenied):
            await provider.aresolve(client)
