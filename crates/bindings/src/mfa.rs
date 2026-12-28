//! Primitives of the admin's second factor: TOTP (RFC 6238) and authenticated
//! encryption of the stored secret.
//!
//! Both are built from `ring`, which the TLS stack already depends on: HMAC for
//! the one-time codes (SHA-1 by default, the algorithm every authenticator app
//! implements; SHA-256 and SHA-512 on request) and AES-256-GCM for the secret at
//! rest. Nothing here keeps state; the caller owns
//! the replay rule and the key ring. Secrets, keys and codes never appear in an
//! error message.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use ring::aead::{Aad, LessSafeKey, Nonce, UnboundKey, AES_256_GCM, NONCE_LEN};
use ring::hmac;
use subtle::ConstantTimeEq;

const MIN_DIGITS: u32 = 6;
const MAX_DIGITS: u32 = 8;
const MAX_WINDOW: u64 = 5;
const MAX_SECRET: usize = 128;
pub const KEY_LEN: usize = 32;
const MAX_SEALED: usize = 65_536;

/// The shape of a code: how many digits, and the HMAC that makes it.
#[derive(Clone, Copy)]
pub struct Shape {
    digits: u32,
    algorithm: hmac::Algorithm,
}

/// What authenticator apps assume: six digits of HMAC-SHA1.
impl Default for Shape {
    fn default() -> Self {
        Self {
            digits: MIN_DIGITS,
            algorithm: hmac::HMAC_SHA1_FOR_LEGACY_USE_ONLY,
        }
    }
}

impl Shape {
    pub fn new(digits: u32, algorithm: &str) -> Result<Self, &'static str> {
        if !(MIN_DIGITS..=MAX_DIGITS).contains(&digits) {
            return Err("a TOTP code has 6 to 8 digits");
        }
        let algorithm = match algorithm {
            "SHA1" => hmac::HMAC_SHA1_FOR_LEGACY_USE_ONLY,
            "SHA256" => hmac::HMAC_SHA256,
            "SHA512" => hmac::HMAC_SHA512,
            _ => return Err("a TOTP algorithm is SHA1, SHA256 or SHA512"),
        };
        Ok(Self { digits, algorithm })
    }
}

/// The code of one time step (RFC 4226 dynamic truncation).
pub fn code(secret: &[u8], step: u64, shape: Shape) -> String {
    let key = hmac::Key::new(shape.algorithm, secret);
    let tag = hmac::sign(&key, &step.to_be_bytes());
    let digest = tag.as_ref();
    let offset = usize::from(digest[digest.len() - 1] & 0x0f);
    let binary = u32::from_be_bytes([
        digest[offset] & 0x7f,
        digest[offset + 1],
        digest[offset + 2],
        digest[offset + 3],
    ]);
    format!(
        "{:0width$}",
        binary % 10_u32.pow(shape.digits),
        width = shape.digits as usize
    )
}

/// The latest step within `window` steps of `now_step` whose code equals `given`.
/// Every candidate is compared, in constant time and without stopping early, so
/// the time taken does not say which step (if any) matched.
pub fn matching_step(
    secret: &[u8],
    now_step: u64,
    window: u64,
    given: &str,
    shape: Shape,
) -> Option<u64> {
    if secret.is_empty() || secret.len() > MAX_SECRET || window > MAX_WINDOW {
        return None;
    }
    let digits = shape.digits as usize;
    let shaped = given.len() == digits && given.bytes().all(|b| b.is_ascii_digit());
    // A malformed code is still compared, against a filler of the same length.
    let filler = "-".repeat(digits);
    let given = if shaped { given } else { &filler };
    let mut found = None;
    for step in now_step.saturating_sub(window)..=now_step.saturating_add(window) {
        let expected = code(secret, step, shape);
        let equal: bool = expected.as_bytes().ct_eq(given.as_bytes()).into();
        if equal && shaped {
            found = Some(step);
        }
    }
    found
}

fn key_of(key: &[u8]) -> Result<LessSafeKey, &'static str> {
    if key.len() != KEY_LEN {
        return Err("the encryption key must be 32 bytes");
    }
    let unbound = UnboundKey::new(&AES_256_GCM, key).map_err(|_| "invalid encryption key")?;
    Ok(LessSafeKey::new(unbound))
}

/// `nonce || ciphertext || tag` of `plaintext`, with a fresh random nonce. `aad`
/// is authenticated but not stored: opening with a different one fails.
pub fn seal(key: &[u8], aad: &[u8], plaintext: &[u8]) -> Result<Vec<u8>, &'static str> {
    if plaintext.len() > MAX_SEALED {
        return Err("the value to encrypt is too long");
    }
    let sealing = key_of(key)?;
    let mut nonce = [0_u8; NONCE_LEN];
    getrandom::fill(&mut nonce).map_err(|_| "the system random generator failed")?;
    let mut out = plaintext.to_vec();
    sealing
        .seal_in_place_append_tag(
            Nonce::assume_unique_for_key(nonce),
            Aad::from(aad),
            &mut out,
        )
        .map_err(|_| "encryption failed")?;
    let mut sealed = nonce.to_vec();
    sealed.extend_from_slice(&out);
    Ok(sealed)
}

/// The plaintext of `seal`'s output; any wrong key, `aad` or altered byte is the
/// same error.
pub fn open(key: &[u8], aad: &[u8], sealed: &[u8]) -> Result<Vec<u8>, &'static str> {
    let opening = key_of(key)?;
    if sealed.len() <= NONCE_LEN || sealed.len() > MAX_SEALED + NONCE_LEN + 16 {
        return Err("the encrypted value is malformed");
    }
    let (nonce, rest) = sealed.split_at(NONCE_LEN);
    let nonce = Nonce::try_assume_unique_for_key(nonce).map_err(|_| "malformed nonce")?;
    let mut buffer = rest.to_vec();
    let plain = opening
        .open_in_place(nonce, Aad::from(aad), &mut buffer)
        .map_err(|_| "the encrypted value cannot be decrypted with this key")?;
    Ok(plain.to_vec())
}

#[pyfunction]
#[pyo3(signature = (secret, step, digits=6, algorithm="SHA1"))]
pub fn totp_code(secret: &[u8], step: u64, digits: u32, algorithm: &str) -> PyResult<String> {
    let shape = Shape::new(digits, algorithm).map_err(PyValueError::new_err)?;
    Ok(code(secret, step, shape))
}

#[pyfunction]
#[pyo3(signature = (secret, now_step, window, given, digits=6, algorithm="SHA1"))]
pub fn totp_match(
    secret: &[u8],
    now_step: u64,
    window: u64,
    given: &str,
    digits: u32,
    algorithm: &str,
) -> PyResult<Option<u64>> {
    let shape = Shape::new(digits, algorithm).map_err(PyValueError::new_err)?;
    Ok(matching_step(secret, now_step, window, given, shape))
}

#[pyfunction]
pub fn aead_seal<'py>(
    py: Python<'py>,
    key: &[u8],
    aad: &[u8],
    plaintext: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    let sealed = seal(key, aad, plaintext).map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &sealed))
}

#[pyfunction]
pub fn aead_open<'py>(
    py: Python<'py>,
    key: &[u8],
    aad: &[u8],
    sealed: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    let plain = open(key, aad, sealed).map_err(PyValueError::new_err)?;
    Ok(PyBytes::new(py, &plain))
}

#[cfg(test)]
mod tests {
    use super::*;

    const RFC_SECRET: &[u8] = b"12345678901234567890";
    const STEP_SECONDS: u64 = 30;

    #[test]
    fn codes_match_the_rfc_6238_vectors() {
        // RFC 6238 appendix B lists eight digits; the six-digit code is their tail.
        for (seconds, expected) in [
            (59_u64, "287082"),
            (1_111_111_109, "081804"),
            (1_111_111_111, "050471"),
            (1_234_567_890, "005924"),
            (2_000_000_000, "279037"),
            (20_000_000_000, "353130"),
        ] {
            assert_eq!(
                code(RFC_SECRET, seconds / STEP_SECONDS, Shape::default()),
                expected
            );
        }
    }

    #[test]
    fn the_window_accepts_neighbouring_steps_only() {
        let now = 1_000_u64;
        for (step, accepted) in [(now - 2, false), (now - 1, true), (now, true)] {
            let given = code(RFC_SECRET, step, Shape::default());
            let found = matching_step(RFC_SECRET, now, 1, &given, Shape::default());
            assert_eq!(found == Some(step), accepted, "step {step}");
        }
        let ahead = code(RFC_SECRET, now + 1, Shape::default());
        assert_eq!(
            matching_step(RFC_SECRET, now, 1, &ahead, Shape::default()),
            Some(now + 1)
        );
        let far = code(RFC_SECRET, now + 2, Shape::default());
        assert_eq!(
            matching_step(RFC_SECRET, now, 1, &far, Shape::default()),
            None
        );
    }

    #[test]
    fn malformed_codes_never_match() {
        for bad in ["", "12345", "1234567", "12345a", "２８７０８２", "      "] {
            assert_eq!(
                matching_step(RFC_SECRET, 1, 1, bad, Shape::default()),
                None,
                "{bad:?}"
            );
        }
        assert_eq!(matching_step(b"", 1, 1, "287082", Shape::default()), None);
    }

    #[test]
    fn a_step_near_zero_does_not_underflow() {
        let given = code(RFC_SECRET, 0, Shape::default());
        assert_eq!(
            matching_step(RFC_SECRET, 0, 1, &given, Shape::default()),
            Some(0)
        );
    }

    #[test]
    fn sealed_values_open_only_with_the_same_key_and_context() {
        let key = [7_u8; KEY_LEN];
        let sealed = seal(&key, b"user-1", b"secret bytes").unwrap();
        assert_eq!(open(&key, b"user-1", &sealed).unwrap(), b"secret bytes");
        assert!(open(&[8_u8; KEY_LEN], b"user-1", &sealed).is_err());
        assert!(open(&key, b"user-2", &sealed).is_err());
        let mut altered = sealed.clone();
        *altered.last_mut().unwrap() ^= 1;
        assert!(open(&key, b"user-1", &altered).is_err());
        assert!(open(&key, b"user-1", &sealed[..NONCE_LEN]).is_err());
    }

    #[test]
    fn each_seal_uses_a_fresh_nonce_and_keys_must_be_32_bytes() {
        let key = [1_u8; KEY_LEN];
        assert_ne!(
            seal(&key, b"", b"same").unwrap(),
            seal(&key, b"", b"same").unwrap()
        );
        assert!(seal(&key[..16], b"", b"x").is_err());
    }
}
