//! The crypto provider of every TLS connection Hinoki opens or accepts: `ring`,
//! with the hybrid post-quantum key exchange `X25519MLKEM768` offered first.
//! `ring` has no ML-KEM, so that one group comes from `aws-lc-rs`. A peer
//! without it negotiates a classic group as before.
//!
//! Both providers are compiled, so `ClientConfig::builder()` has no default of
//! its own and panics without one: build with [`client`] and [`server`], and
//! call [`install`] before a dependency that calls `builder()` itself.

#![forbid(unsafe_code)]

use std::sync::{Arc, Once, OnceLock};

use rustls::crypto::{aws_lc_rs, CryptoProvider};
use rustls::{ClientConfig, ConfigBuilder, ServerConfig, WantsVerifier};

#[allow(deprecated)] // ring's default provider: deprecated for lacking ML-KEM
fn build() -> CryptoProvider {
    let mut provider = rustls::crypto::ring::default_provider();
    provider
        .kx_groups
        .insert(0, aws_lc_rs::kx_group::X25519MLKEM768);
    provider
}

/// The shared provider.
pub fn provider() -> Arc<CryptoProvider> {
    static PROVIDER: OnceLock<Arc<CryptoProvider>> = OnceLock::new();
    PROVIDER.get_or_init(|| Arc::new(build())).clone()
}

/// Make it the default of this binary. Cheap to call again.
pub fn install() {
    static INSTALLED: Once = Once::new();
    INSTALLED.call_once(|| {
        let _ = build().install_default();
    });
}

/// A client configuration with the safe protocol versions.
pub fn client() -> ConfigBuilder<ClientConfig, WantsVerifier> {
    install();
    ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .expect("the provider supports the default protocol versions")
}

/// A server configuration with the safe protocol versions.
pub fn server() -> ConfigBuilder<ServerConfig, WantsVerifier> {
    install();
    ServerConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .expect("the provider supports the default protocol versions")
}
