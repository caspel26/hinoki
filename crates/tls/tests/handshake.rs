//! Which key exchange two peers end up with.

use std::path::Path;
use std::sync::Arc;

use rustls::crypto::CryptoProvider;
use rustls::{ClientConfig, ClientConnection, NamedGroup, RootCertStore, ServerConnection};
use rustls_pki_types::pem::PemObject;
use rustls_pki_types::{CertificateDer, PrivateKeyDer};

fn fixture(name: &str) -> std::path::PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/tls")
        .join(name)
}

fn certificate() -> CertificateDer<'static> {
    CertificateDer::from_pem_file(fixture("localhost-cert.pem")).unwrap()
}

#[allow(deprecated)]
fn ring_only() -> Arc<CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

fn negotiated(client: Arc<CryptoProvider>, server: Arc<CryptoProvider>) -> NamedGroup {
    let mut roots = RootCertStore::empty();
    roots.add(certificate()).unwrap();
    let client = ClientConfig::builder_with_provider(client)
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_root_certificates(roots)
        .with_no_client_auth();
    let key = PrivateKeyDer::from_pem_file(fixture("localhost-key.pem")).unwrap();
    let server = rustls::ServerConfig::builder_with_provider(server)
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(vec![certificate()], key)
        .unwrap();
    let mut near =
        ClientConnection::new(Arc::new(client), "localhost".try_into().unwrap()).unwrap();
    let mut far = ServerConnection::new(Arc::new(server)).unwrap();
    while near.is_handshaking() || far.is_handshaking() {
        let mut wire = Vec::new();
        near.write_tls(&mut wire).unwrap();
        far.read_tls(&mut wire.as_slice()).unwrap();
        far.process_new_packets().unwrap();
        let mut wire = Vec::new();
        far.write_tls(&mut wire).unwrap();
        near.read_tls(&mut wire.as_slice()).unwrap();
        near.process_new_packets().unwrap();
    }
    near.negotiated_key_exchange_group().unwrap().name()
}

#[test]
fn two_hinoki_peers_use_the_hybrid_group() {
    let group = negotiated(hinoki_tls::provider(), hinoki_tls::provider());
    assert_eq!(group, NamedGroup::X25519MLKEM768);
}

#[test]
fn a_peer_without_it_negotiates_what_it_did_before() {
    let before = negotiated(ring_only(), ring_only());
    for (client, server) in [
        (ring_only(), hinoki_tls::provider()),
        (hinoki_tls::provider(), ring_only()),
    ] {
        assert_eq!(negotiated(client, server), before);
    }
}

#[test]
#[allow(deprecated)] // the plain builder is what the drivers call
fn installing_makes_the_plain_builder_work() {
    hinoki_tls::install();
    hinoki_tls::install();
    let config = ClientConfig::builder()
        .with_root_certificates(RootCertStore::empty())
        .with_no_client_auth();
    let first = config.crypto_provider().kx_groups[0].name();
    assert_eq!(first, NamedGroup::X25519MLKEM768);
}
