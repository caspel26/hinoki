//! JWT keys from PEM text, and the private half of `RS256` and `ES256`.
//!
//! Only enough DER is read to tell the kind of a key and to take a public key
//! or an Ed25519 seed out of it; private RSA and P-256 keys are parsed and
//! validated by `ring`. No message echoes key bytes.

use base64::engine::general_purpose::STANDARD;
use base64::Engine;
use ed25519_dalek::SigningKey;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use ring::rand::SystemRandom;
use ring::signature::{
    EcdsaKeyPair, KeyPair, RsaKeyPair, ECDSA_P256_SHA256_FIXED_SIGNING, RSA_PKCS1_SHA256,
};

use crate::jwk;

const INTEGER: u8 = 0x02;
const BIT_STRING: u8 = 0x03;
const OCTET_STRING: u8 = 0x04;
const OID: u8 = 0x06;
const SEQUENCE: u8 = 0x30;

const RSA_ENCRYPTION: &[u8] = &[0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01];
const EC_PUBLIC_KEY: &[u8] = &[0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01];
const PRIME256V1: &[u8] = &[0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07];
const ED25519: &[u8] = &[0x2b, 0x65, 0x70];

const NOT_A_KEY: &str = "the PEM block does not hold a supported key";
const CONVERT: &str = "convert it with: openssl pkcs8 -topk8 -nocrypt -in key.pem";

/// `(algorithm, key material, is public)`, the shape `hinoki.crypto` builds from.
type Parts = (&'static str, Vec<u8>, bool);

/// The contents of the next element when it has `tag`, and what follows it.
fn element(input: &[u8], tag: u8) -> Option<(&[u8], &[u8])> {
    let (found, rest) = input.split_first()?;
    let (first, rest) = rest.split_first()?;
    let (length, rest) = match *first {
        short @ 0..=0x7f => (usize::from(short), rest),
        0x81 => {
            let (one, rest) = rest.split_first()?;
            (usize::from(*one), rest)
        }
        0x82 => {
            let (two, rest) = rest.split_first_chunk::<2>()?;
            (usize::from(u16::from_be_bytes(*two)), rest)
        }
        _ => return None,
    };
    if *found != tag || length > rest.len() {
        return None;
    }
    Some(rest.split_at(length))
}

/// A whole document that is one element with `tag`.
fn only(input: &[u8], tag: u8) -> Option<&[u8]> {
    element(input, tag).and_then(|(contents, rest)| rest.is_empty().then_some(contents))
}

/// The algorithm an `AlgorithmIdentifier` names.
fn algorithm_of(identifier: &[u8]) -> Option<&'static str> {
    let (oid, parameters) = element(identifier, OID)?;
    match oid {
        RSA_ENCRYPTION => Some("RS256"),
        ED25519 => Some("EdDSA"),
        EC_PUBLIC_KEY => (only(parameters, OID)? == PRIME256V1).then_some("ES256"),
        _ => None,
    }
}

fn unsigned(bytes: &[u8]) -> &[u8] {
    let zeros = bytes.iter().take_while(|byte| **byte == 0).count();
    &bytes[zeros..]
}

/// The public material of an `RSAPublicKey` (`SEQUENCE { n, e }`).
fn rsa_public(der: &[u8]) -> Result<Vec<u8>, &'static str> {
    let body = only(der, SEQUENCE).ok_or(NOT_A_KEY)?;
    let (n, rest) = element(body, INTEGER).ok_or(NOT_A_KEY)?;
    let e = only(rest, INTEGER).ok_or(NOT_A_KEY)?;
    jwk::rsa_material(unsigned(n), unsigned(e)).ok_or("RSA public keys are 2048 to 8192 bits")
}

/// A `SubjectPublicKeyInfo` (`PUBLIC KEY`).
fn public_key(der: &[u8]) -> Result<Parts, &'static str> {
    let body = only(der, SEQUENCE).ok_or(NOT_A_KEY)?;
    let (identifier, rest) = element(body, SEQUENCE).ok_or(NOT_A_KEY)?;
    let algorithm = algorithm_of(identifier).ok_or(NOT_A_KEY)?;
    let bits = only(rest, BIT_STRING).ok_or(NOT_A_KEY)?;
    let key = bits.strip_prefix(&[0]).ok_or(NOT_A_KEY)?;
    let material = match algorithm {
        "RS256" => rsa_public(key)?,
        "ES256" if jwk::es256_point(key) => key.to_vec(),
        "EdDSA" if key.len() == 32 => key.to_vec(),
        _ => return Err(NOT_A_KEY),
    };
    Ok((algorithm, material, true))
}

/// A PKCS#8 `PrivateKeyInfo` (`PRIVATE KEY`). An Ed25519 key is its seed; the
/// others stay DER, which `ring` validates when the key is built.
fn private_key(der: &[u8]) -> Result<Parts, &'static str> {
    let body = only(der, SEQUENCE).ok_or(NOT_A_KEY)?;
    let (version, rest) = element(body, INTEGER).ok_or(NOT_A_KEY)?;
    let (identifier, rest) = element(rest, SEQUENCE).ok_or(NOT_A_KEY)?;
    let algorithm = algorithm_of(identifier).ok_or(NOT_A_KEY)?;
    if algorithm != "EdDSA" {
        return Ok((algorithm, der.to_vec(), false));
    }
    let (wrapped, extra) = element(rest, OCTET_STRING).ok_or(NOT_A_KEY)?;
    let seed = only(wrapped, OCTET_STRING).and_then(|seed| <[u8; 32]>::try_from(seed).ok());
    let seed = seed.ok_or(NOT_A_KEY)?;
    if !ed25519_tail(version, extra, &seed) {
        return Err(NOT_A_KEY);
    }
    Ok((algorithm, seed.to_vec(), false))
}

/// Whether what follows the seed fits the version: nothing in version 1
/// (``0``), at most the matching public key in version 2 (``1``).
fn ed25519_tail(version: &[u8], extra: &[u8], seed: &[u8; 32]) -> bool {
    match version {
        [0] => extra.is_empty(),
        [1] => {
            let public = SigningKey::from_bytes(seed).verifying_key();
            extra.is_empty() || (extra.len() <= 37 && extra.ends_with(public.as_bytes()))
        }
        _ => false,
    }
}

/// The label and DER bytes of the one PEM block of `text`.
fn block(text: &str) -> Result<(&str, Vec<u8>), &'static str> {
    const ONE: &str = "expected one PEM block (-----BEGIN ... KEY-----)";
    let after = text.trim().strip_prefix("-----BEGIN ").ok_or(ONE)?;
    let (label, rest) = after.split_once("-----").ok_or(ONE)?;
    let body = rest
        .strip_suffix(&format!("-----END {label}-----"))
        .ok_or(ONE)?;
    let encoded: String = body.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    if body.contains("-----") {
        return Err(ONE);
    }
    let der = STANDARD
        .decode(encoded)
        .map_err(|_| "the PEM block is not valid base64 (encrypted keys are not read)")?;
    Ok((label, der))
}

fn parse(text: &str) -> Result<Parts, String> {
    let (label, der) = block(text)?;
    match label {
        "PRIVATE KEY" => Ok(private_key(&der)?),
        "RSA PRIVATE KEY" => Ok(("RS256", der, false)),
        "PUBLIC KEY" => Ok(public_key(&der)?),
        "ENCRYPTED PRIVATE KEY" | "EC PRIVATE KEY" => {
            Err(format!("{label} blocks are not read; {CONVERT}"))
        }
        // The label is not quoted: it is the caller's text.
        _ => Err("only PRIVATE KEY, RSA PRIVATE KEY and PUBLIC KEY blocks are read".into()),
    }
}

#[pyfunction]
#[pyo3(name = "_pem_key")]
pub fn pem_key(text: &str) -> PyResult<(&'static str, Vec<u8>, bool)> {
    parse(text).map_err(PyValueError::new_err)
}

fn rsa_pair(der: &[u8]) -> Option<RsaKeyPair> {
    RsaKeyPair::from_pkcs8(der)
        .or_else(|_| RsaKeyPair::from_der(der))
        .ok()
}

fn ec_pair(der: &[u8]) -> Option<EcdsaKeyPair> {
    let random = SystemRandom::new();
    EcdsaKeyPair::from_pkcs8(&ECDSA_P256_SHA256_FIXED_SIGNING, der, &random).ok()
}

/// The public material of a private `RS256` key, which verifiers use.
pub(crate) fn rsa_public_half(der: &[u8]) -> Option<Vec<u8>> {
    // ``ring`` states the public key as a DER ``RSAPublicKey``.
    rsa_public(rsa_pair(der)?.public().as_ref()).ok()
}

/// The public point of a private `ES256` key.
pub(crate) fn ec_public_half(der: &[u8]) -> Option<Vec<u8>> {
    Some(ec_pair(der)?.public_key().as_ref().to_vec())
}

pub(crate) fn sign_rsa(der: &[u8], message: &[u8]) -> Option<Vec<u8>> {
    let pair = rsa_pair(der)?;
    let mut signature = vec![0; pair.public().modulus_len()];
    pair.sign(
        &RSA_PKCS1_SHA256,
        &SystemRandom::new(),
        message,
        &mut signature,
    )
    .ok()?;
    Some(signature)
}

pub(crate) fn sign_ec(der: &[u8], message: &[u8]) -> Option<Vec<u8>> {
    let signature = ec_pair(der)?.sign(&SystemRandom::new(), message).ok()?;
    Some(signature.as_ref().to_vec())
}
