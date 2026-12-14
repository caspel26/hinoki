"""TLS options of ``hinoki.http.clients``, over real handshakes.

Certificates are generated for each run with the ``openssl`` command line tool,
so no key is ever stored in the repository.
"""

from __future__ import annotations

import logging
import shutil
import ssl
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hinoki.fields import Secret
from hinoki.http.clients import TLS, HTTPClient, HTTPClientError, Retry

OPENSSL = shutil.which("openssl")
pytestmark = pytest.mark.skipif(OPENSSL is None, reason="openssl is not installed")


@dataclass
class Pki:
    ca: str
    server_cert: Path
    server_key: Path
    client_cert: str
    client_key: str
    other_key: str


def _openssl(*args: object) -> None:
    assert OPENSSL is not None
    subprocess.run(
        [OPENSSL, *map(str, args)], check=True, capture_output=True, timeout=60
    )


def _new_key(path: Path) -> None:
    # named_curve: LibreSSL writes explicit parameters otherwise, which TLS refuses.
    _openssl(
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-pkeyopt",
        "ec_param_enc:named_curve",
        "-out",
        path,
    )


def _issue(root: Path, name: str, extensions: str) -> tuple[Path, Path]:
    key, csr, cert = (root / f"{name}.{kind}" for kind in ("key", "csr", "crt"))
    _new_key(key)
    _openssl("req", "-new", "-key", key, "-subj", f"/CN={name}", "-out", csr)
    ext = root / f"{name}.ext"
    ext.write_text(f"basicConstraints=CA:FALSE\n{extensions}\n")
    _openssl(
        "x509", "-req", "-in", csr, "-CA", root / "ca.crt", "-CAkey", root / "ca.key",
        "-CAcreateserial", "-days", "2", "-sha256", "-extfile", ext, "-out", cert,
    )  # fmt: skip
    return cert, key


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    root = tmp_path_factory.mktemp("pki")
    _new_key(root / "ca.key")
    _openssl(
        "req", "-x509", "-new", "-key", root / "ca.key", "-subj", "/CN=test-ca",
        "-days", "2", "-sha256", "-addext", "keyUsage=critical,keyCertSign",
        "-out", root / "ca.crt",
    )  # fmt: skip
    server = _issue(
        root,
        "localhost",
        "subjectAltName=DNS:localhost\nextendedKeyUsage=serverAuth",
    )
    client = _issue(root, "client", "extendedKeyUsage=clientAuth")
    _new_key(root / "other.key")
    return Pki(
        ca=(root / "ca.crt").read_text(),
        server_cert=server[0],
        server_key=server[1],
        client_cert=client[0].read_text(),
        client_key=client[1].read_text(),
        other_key=(root / "other.key").read_text(),
    )


class _PeerHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        peer: Any = self.connection.getpeercert()
        names = [value for rdn in (peer or {}).get("subject", ()) for _, value in rdn]
        body = ",".join(names).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return None


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: object, client_address: object) -> None:
        return None  # refused handshakes are the point of several tests


def _serve(pki: Pki, *, require_client: bool) -> Iterator[str]:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pki.server_cert, pki.server_key)
    if require_client:
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=pki.ca)
    server = _QuietServer(("127.0.0.1", 0), _PeerHandler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def plain_url(pki: Pki) -> Iterator[str]:
    yield from _serve(pki, require_client=False)


@pytest.fixture
def mutual_url(pki: Pki) -> Iterator[str]:
    yield from _serve(pki, require_client=True)


async def _peer(url: str, tls: TLS) -> str:
    async with HTTPClient(
        base_url=url, tls=tls, retry=Retry(attempts=1), allow_private_addresses=True
    ) as client:
        return (await client.aget("/")).text


async def test_an_extra_ca_makes_a_private_server_trusted(
    pki: Pki, plain_url: str
) -> None:
    with pytest.raises(HTTPClientError):
        await _peer(plain_url, TLS())
    assert await _peer(plain_url, TLS(ca=pki.ca)) == ""


async def test_verification_can_be_turned_off_and_says_so(
    plain_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="hinoki.http.clients"):
        assert await _peer(plain_url, TLS(verify=False)) == ""
    assert "does not verify server certificates" in caplog.text


async def test_each_client_presents_only_its_own_certificate(
    pki: Pki, mutual_url: str
) -> None:
    identified = TLS(cert=pki.client_cert, key=Secret(pki.client_key), ca=pki.ca)
    async with (
        HTTPClient(
            base_url=mutual_url, tls=identified, allow_private_addresses=True
        ) as known,
        HTTPClient(
            base_url=mutual_url, tls=TLS(ca=pki.ca), allow_private_addresses=True
        ) as anonymous,
    ):
        assert (await known.aget("/")).text == "client"
        with pytest.raises(HTTPClientError):
            await anonymous.aget("/")
        assert (await known.aget("/")).text == "client"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cert": "junk"}, "client certificate is not"),
        ({"key": "junk-secret"}, "client key is not"),
        ({"ca": "junk"}, "CA bundle"),
    ],
)
def test_unreadable_material_is_refused_without_echoing_it(
    pki: Pki, changes: dict[str, str], message: str
) -> None:
    material: dict[str, Any] = {
        "cert": pki.client_cert,
        "key": pki.client_key,
        "ca": pki.ca,
    }
    with pytest.raises(ValueError, match=message) as refused:
        HTTPClient(tls=TLS(**{**material, **changes}))
    assert "junk" not in str(refused.value)


def test_a_key_that_does_not_match_the_certificate_is_refused(pki: Pki) -> None:
    with pytest.raises(ValueError, match="cannot be used together"):
        HTTPClient(tls=TLS(cert=pki.client_cert, key=pki.other_key))


def test_the_key_never_shows_and_incomplete_settings_are_refused(pki: Pki) -> None:
    tls = TLS(cert=pki.client_cert, key=pki.client_key)
    client = HTTPClient(tls=tls)
    assert "PRIVATE KEY" not in repr(tls) + repr(client)
    with pytest.raises(ValueError, match="together"):
        TLS(cert=pki.client_cert)
    with pytest.raises(ValueError, match="no effect"):
        TLS(ca=pki.ca, verify=False)
