//! AES-GCM for a payload whose format the caller's clients already fix:
//! `nonce || ciphertext || tag`, raw bytes. `KeyRing` (`mfa.rs`) has its own.

use aes_gcm::aead::consts::U12;
use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::aes::Aes192;
use aes_gcm::{Aes128Gcm, Aes256Gcm, AesGcm};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

const NONCE_LEN: usize = 12;
const TAG_LEN: usize = 16;
/// Bytes a plaintext, or its `aad`, may hold.
const MAX_PLAINTEXT: usize = 1 << 20;

const BAD_KEY: &str = "an AES key is 16, 24 or 32 bytes long";
const BAD_PAYLOAD: &str = "the payload does not open with this key and aad";
const BAD_AAD: &str = "the aad is too long";
const BAD_SIZE: &str = "the payload is too long";

/// Run `$body` with `$cipher` bound to AES-GCM of the key's size.
macro_rules! with_cipher {
    ($key:expr, $cipher:ident => $body:expr) => {
        match $key.len() {
            16 => {
                let $cipher = Aes128Gcm::new_from_slice($key).map_err(|_| BAD_KEY)?;
                $body
            }
            24 => {
                let $cipher = AesGcm::<Aes192, U12>::new_from_slice($key).map_err(|_| BAD_KEY)?;
                $body
            }
            32 => {
                let $cipher = Aes256Gcm::new_from_slice($key).map_err(|_| BAD_KEY)?;
                $body
            }
            _ => return Err(BAD_KEY),
        }
    };
}

fn encrypt(key: &[u8], plaintext: &[u8], aad: &[u8]) -> Result<Vec<u8>, &'static str> {
    if plaintext.len() > MAX_PLAINTEXT {
        return Err("the value to encrypt is too long");
    }
    if aad.len() > MAX_PLAINTEXT {
        return Err(BAD_AAD);
    }
    let mut nonce = [0_u8; NONCE_LEN];
    getrandom::fill(&mut nonce).map_err(|_| "the system random generator failed")?;
    let payload = Payload {
        msg: plaintext,
        aad,
    };
    let body = with_cipher!(key, cipher => cipher.encrypt(&nonce.into(), payload))
        .map_err(|_| "encryption failed")?;
    Ok([&nonce[..], &body].concat())
}

fn decrypt(key: &[u8], sealed: &[u8], aad: &[u8]) -> Result<Vec<u8>, &'static str> {
    if aad.len() > MAX_PLAINTEXT {
        return Err(BAD_AAD);
    }
    if sealed.len() > NONCE_LEN + MAX_PLAINTEXT + TAG_LEN {
        return Err(BAD_SIZE);
    }
    if sealed.len() < NONCE_LEN + TAG_LEN {
        return Err(BAD_PAYLOAD);
    }
    let (head, body) = sealed.split_at(NONCE_LEN);
    let nonce: [u8; NONCE_LEN] = head.try_into().map_err(|_| BAD_PAYLOAD)?;
    let payload = Payload { msg: body, aad };
    with_cipher!(key, cipher => cipher.decrypt(&nonce.into(), payload)).map_err(|_| BAD_PAYLOAD)
}

#[pyfunction]
pub fn gcm_encrypt<'py>(
    py: Python<'py>,
    key: &[u8],
    plaintext: &[u8],
    aad: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    let sealed = encrypt(key, plaintext, aad).map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &sealed))
}

#[pyfunction]
pub fn gcm_decrypt<'py>(
    py: Python<'py>,
    key: &[u8],
    sealed: &[u8],
    aad: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    let plain = decrypt(key, sealed, aad).map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &plain))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Fresh bytes, so no test holds a key or a payload in its source.
    fn random(size: usize) -> Vec<u8> {
        let mut bytes = vec![0; size];
        getrandom::fill(&mut bytes).unwrap();
        bytes
    }

    #[test]
    fn every_key_size_round_trips_and_refuses_changes() {
        for size in [16, 24, 32] {
            let key = random(size);
            let mut sealed = encrypt(&key, b"text", b"aad").unwrap();
            assert_eq!(sealed.len(), NONCE_LEN + 4 + TAG_LEN);
            assert_eq!(decrypt(&key, &sealed, b"aad").unwrap(), b"text");
            assert_eq!(decrypt(&key, &sealed, b"other"), Err(BAD_PAYLOAD));
            *sealed.last_mut().unwrap() ^= 1;
            assert_eq!(decrypt(&key, &sealed, b"aad"), Err(BAD_PAYLOAD));
        }
        let key = random(16);
        assert_eq!(encrypt(&random(20), b"", b""), Err(BAD_KEY));
        assert_eq!(decrypt(&key, &random(27), b""), Err(BAD_PAYLOAD));
        let large = vec![0_u8; MAX_PLAINTEXT + NONCE_LEN + TAG_LEN + 1];
        assert_eq!(decrypt(&key, &large, b""), Err(BAD_SIZE));
        assert_eq!(decrypt(&key, &random(28), &large), Err(BAD_AAD));
        assert_eq!(encrypt(&key, b"", &large), Err(BAD_AAD));
    }
}
