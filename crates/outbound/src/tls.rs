//! TLS configuration of one client: client certificate, extra roots, verification.

use std::sync::{Arc, OnceLock};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{ring, verify_tls12_signature, verify_tls13_signature, CryptoProvider};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use rustls::{
    ClientConfig, ConfigBuilder, DigitallySignedStruct, RootCertStore, SignatureScheme,
    WantsVerifier,
};

/// PEM material and verification switch. Deliberately not `Debug`: it holds a key.
pub struct TlsSettings {
    pub cert_pem: Option<String>,
    pub key_pem: Option<String>,
    pub ca_pem: Option<String>,
    pub verify: bool,
}

impl Default for TlsSettings {
    fn default() -> Self {
        Self {
            cert_pem: None,
            key_pem: None,
            ca_pem: None,
            verify: true,
        }
    }
}

/// Why a configuration was refused. Messages never carry the material itself.
#[derive(Debug, PartialEq, Eq)]
pub enum TlsSettingsError {
    Certificate,
    Key,
    Pair,
    Ca,
    Incomplete,
}

impl std::fmt::Display for TlsSettingsError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Certificate => "client certificate is not a readable PEM certificate",
            Self::Key => "client key is not a readable unencrypted PEM private key",
            Self::Pair => "client certificate and key cannot be used together",
            Self::Ca => "CA bundle is not a readable PEM certificate list",
            Self::Incomplete => "client certificate and key are given together",
        })
    }
}

impl std::error::Error for TlsSettingsError {}

fn public_roots() -> RootCertStore {
    let mut roots = RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    roots
}

// ring is deprecated for lacking post-quantum key exchange; changing provider is
// a separate decision.
#[allow(deprecated)]
fn builder() -> ConfigBuilder<ClientConfig, WantsVerifier> {
    ClientConfig::builder_with_provider(Arc::new(ring::default_provider()))
        .with_safe_default_protocol_versions()
        .expect("ring supports the default protocol versions")
}

/// The configuration of every client that changes nothing about TLS.
pub fn default_config() -> Arc<ClientConfig> {
    static CONFIG: OnceLock<Arc<ClientConfig>> = OnceLock::new();
    Arc::clone(CONFIG.get_or_init(|| {
        Arc::new(
            builder()
                .with_root_certificates(public_roots())
                .with_no_client_auth(),
        )
    }))
}

fn certificates(pem: &str) -> Option<Vec<CertificateDer<'static>>> {
    let found: Result<Vec<_>, _> = CertificateDer::pem_slice_iter(pem.as_bytes()).collect();
    found.ok().filter(|list| !list.is_empty())
}

fn trusted_roots(extra: Option<&str>) -> Result<RootCertStore, TlsSettingsError> {
    let mut roots = public_roots();
    if let Some(pem) = extra {
        for certificate in certificates(pem).ok_or(TlsSettingsError::Ca)? {
            roots.add(certificate).map_err(|_| TlsSettingsError::Ca)?;
        }
    }
    Ok(roots)
}

type Identity = (Vec<CertificateDer<'static>>, PrivateKeyDer<'static>);

fn identity(settings: &TlsSettings) -> Result<Option<Identity>, TlsSettingsError> {
    match (&settings.cert_pem, &settings.key_pem) {
        (None, None) => Ok(None),
        (Some(cert), Some(key)) => {
            let chain = certificates(cert).ok_or(TlsSettingsError::Certificate)?;
            let key =
                PrivateKeyDer::from_pem_slice(key.as_bytes()).map_err(|_| TlsSettingsError::Key)?;
            Ok(Some((chain, key)))
        }
        _ => Err(TlsSettingsError::Incomplete),
    }
}

/// Build the configuration of one client from its settings.
// ring is deprecated for lacking post-quantum key exchange; changing provider is
// a separate decision.
#[allow(deprecated)]
pub fn build(settings: &TlsSettings) -> Result<Arc<ClientConfig>, TlsSettingsError> {
    let verified = if settings.verify {
        builder().with_root_certificates(trusted_roots(settings.ca_pem.as_deref())?)
    } else {
        let provider = Arc::new(ring::default_provider());
        builder()
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(AcceptAnyServer(provider)))
    };
    let config = match identity(settings)? {
        Some((chain, key)) => verified
            .with_client_auth_cert(chain, key)
            .map_err(|_| TlsSettingsError::Pair)?,
        None => verified.with_no_client_auth(),
    };
    Ok(Arc::new(config))
}

/// Used only with `verify: false`: accepts any server certificate, while the
/// handshake signatures are still checked against the certificate presented.
#[derive(Debug)]
struct AcceptAnyServer(Arc<CryptoProvider>);

impl ServerCertVerifier for AcceptAnyServer {
    fn verify_server_cert(
        &self,
        _end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.0.signature_verification_algorithms.supported_schemes()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn refused(settings: TlsSettings) -> TlsSettingsError {
        build(&settings).expect_err("settings were accepted")
    }

    #[test]
    fn unreadable_material_is_refused_without_echoing_it() {
        let secret = "not-pem-secret";
        let error = refused(TlsSettings {
            cert_pem: Some(secret.into()),
            key_pem: Some(secret.into()),
            ..TlsSettings::default()
        });
        assert_eq!(error, TlsSettingsError::Certificate);
        assert!(!error.to_string().contains(secret));
        let ca = refused(TlsSettings {
            ca_pem: Some(secret.into()),
            ..TlsSettings::default()
        });
        assert_eq!(ca, TlsSettingsError::Ca);
    }

    #[test]
    fn a_certificate_needs_its_key() {
        let error = refused(TlsSettings {
            cert_pem: Some("x".into()),
            ..TlsSettings::default()
        });
        assert_eq!(error, TlsSettingsError::Incomplete);
    }
}
