//! Public keys given as JSON Web Keys (RFC 7517) and JWKS documents.
//!
//! Only verification keys of the asymmetric algorithms are read: a document that
//! carries private or symmetric material is never used. A key the verifier could
//! not use is skipped with a short static reason that never echoes its content.

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use ed25519_dalek::{SigningKey, VerifyingKey};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Map, Value};

use crate::jwt::{self, Alg, KeySpec};

const RSA_MIN_BITS: usize = 2048;
const RSA_MAX_BITS: usize = 8192;
/// The largest public exponent the verifier accepts (33 bits).
const RSA_MAX_EXPONENT: u64 = (1 << 33) - 1;
const RSA_MAX_EXPONENT_BYTES: usize = 5;
/// An uncompressed SEC1 point of P-256: `0x04 || x || y`.
const ES256_POINT: usize = 65;
const COORDINATE: usize = 32;
const MAX_KID: usize = 255;
/// No JWK or JWKS document larger than this is parsed.
const MAX_DOCUMENT: usize = 1024 * 1024;
const MAX_KEYS: usize = 256;
const SHARED_KID: &str = "kid shared by several keys";
const PRIVATE_MEMBERS: [&str; 8] = ["d", "p", "q", "dp", "dq", "qi", "oth", "k"];

/// Why a JWK is not used.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub(crate) enum Skip {
    Shape,
    Private,
    Kty,
    Use,
    Algorithm,
    Kid,
    Encoding,
    Size,
    Key,
}

impl Skip {
    pub(crate) fn reason(self) -> &'static str {
        match self {
            Self::Shape => "not a key object",
            Self::Private => "private or symmetric key material",
            Self::Kty => "unsupported key type",
            Self::Use => "not a signature verification key",
            Self::Algorithm => "algorithm not allowed for this key",
            Self::Kid => "unusable kid",
            Self::Encoding => "missing or badly encoded member",
            Self::Size => "unsupported key size or exponent",
            Self::Key => "invalid public key",
        }
    }
}

/// A usable public key: `bytes` is the canonical material of its algorithm.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct ParsedKey {
    pub(crate) kid: Option<String>,
    pub(crate) alg: Alg,
    pub(crate) bytes: Vec<u8>,
}

fn bit_length(bytes: &[u8]) -> usize {
    bytes.first().map_or(0, |first| {
        bytes.len() * 8 - usize::try_from(first.leading_zeros()).unwrap_or(0)
    })
}

fn usable_modulus(n: &[u8]) -> bool {
    n.first().is_some_and(|first| *first != 0)
        && n.last().is_some_and(|last| last & 1 == 1)
        && (RSA_MIN_BITS..=RSA_MAX_BITS).contains(&bit_length(n))
}

fn usable_exponent(e: &[u8]) -> bool {
    if e.len() > RSA_MAX_EXPONENT_BYTES || e.first().is_none_or(|first| *first == 0) {
        return false;
    }
    let value = e
        .iter()
        .fold(0u64, |value, byte| (value << 8) | u64::from(*byte));
    value & 1 == 1 && (3..=RSA_MAX_EXPONENT).contains(&value)
}

/// `(n, e)` of canonical `RS256` material, `u16 BE len(n) || n || e`, when both
/// are minimal big-endian integers the verifier accepts.
pub(crate) fn rsa_parts(bytes: &[u8]) -> Option<(&[u8], &[u8])> {
    let (length, rest) = bytes.split_first_chunk::<2>()?;
    let length = usize::from(u16::from_be_bytes(*length));
    if length >= rest.len() {
        return None;
    }
    let (n, e) = rest.split_at(length);
    (usable_modulus(n) && usable_exponent(e)).then_some((n, e))
}

pub(crate) fn rsa_material(n: &[u8], e: &[u8]) -> Option<Vec<u8>> {
    let length = u16::try_from(n.len()).ok()?;
    let bytes = [&length.to_be_bytes()[..], n, e].concat();
    rsa_parts(&bytes)?;
    Some(bytes)
}

/// Whether `bytes` have the shape of an uncompressed P-256 point. A point that is
/// not on the curve fails every signature when it is used.
pub(crate) fn es256_point(bytes: &[u8]) -> bool {
    bytes.len() == ES256_POINT && bytes[0] == 4
}

fn member(map: &Map<String, Value>, name: &str) -> Result<Vec<u8>, Skip> {
    let text = map
        .get(name)
        .and_then(Value::as_str)
        .ok_or(Skip::Encoding)?;
    URL_SAFE_NO_PAD.decode(text).map_err(|_| Skip::Encoding)
}

/// An integer member without the leading zero octets some libraries add.
fn integer(map: &Map<String, Value>, name: &str) -> Result<Vec<u8>, Skip> {
    let mut bytes = member(map, name)?;
    let zeros = bytes.iter().take_while(|byte| **byte == 0).count();
    bytes.drain(..zeros);
    Ok(bytes)
}

fn coordinate(map: &Map<String, Value>, name: &str) -> Result<[u8; COORDINATE], Skip> {
    member(map, name)?.try_into().map_err(|_| Skip::Size)
}

fn text<'m>(map: &'m Map<String, Value>, name: &str) -> Option<&'m str> {
    map.get(name).and_then(Value::as_str)
}

/// The one algorithm a key of this type and curve verifies.
fn algorithm_of(map: &Map<String, Value>) -> Result<Alg, Skip> {
    match (text(map, "kty"), text(map, "crv")) {
        (Some("RSA"), _) => Ok(Alg::Rs256),
        (Some("EC"), Some("P-256")) => Ok(Alg::Es256),
        (Some("OKP"), Some("Ed25519")) => Ok(Alg::EdDsa),
        _ => Err(Skip::Kty),
    }
}

fn check_purpose(map: &Map<String, Value>) -> Result<(), Skip> {
    if map.contains_key("use") && text(map, "use") != Some("sig") {
        return Err(Skip::Use);
    }
    match map.get("key_ops") {
        None => Ok(()),
        Some(Value::Array(operations))
            if operations.iter().any(|op| op.as_str() == Some("verify")) =>
        {
            Ok(())
        }
        Some(_) => Err(Skip::Use),
    }
}

fn check_algorithm(map: &Map<String, Value>, alg: Alg, allowed: &[Alg]) -> Result<(), Skip> {
    let declared = !map.contains_key("alg") || text(map, "alg") == Some(alg.name());
    if declared && allowed.contains(&alg) {
        Ok(())
    } else {
        Err(Skip::Algorithm)
    }
}

fn key_id(map: &Map<String, Value>) -> Result<Option<String>, Skip> {
    match map.get("kid") {
        None => Ok(None),
        Some(Value::String(kid))
            if (1..=MAX_KID).contains(&kid.len())
                && kid.bytes().all(|b| b == b' ' || b.is_ascii_graphic()) =>
        {
            Ok(Some(kid.clone()))
        }
        Some(_) => Err(Skip::Kid),
    }
}

fn material(map: &Map<String, Value>, alg: Alg) -> Result<Vec<u8>, Skip> {
    match alg {
        Alg::Rs256 => rsa_material(&integer(map, "n")?, &integer(map, "e")?).ok_or(Skip::Size),
        Alg::Es256 => {
            let (x, y) = (coordinate(map, "x")?, coordinate(map, "y")?);
            Ok([&[4u8][..], &x, &y].concat())
        }
        _ => {
            let raw = coordinate(map, "x")?;
            match VerifyingKey::from_bytes(&raw) {
                Ok(key) if !key.is_weak() => Ok(raw.to_vec()),
                _ => Err(Skip::Key),
            }
        }
    }
}

pub(crate) fn parse_jwk(map: &Map<String, Value>, allowed: &[Alg]) -> Result<ParsedKey, Skip> {
    if PRIVATE_MEMBERS.iter().any(|name| map.contains_key(*name)) {
        return Err(Skip::Private);
    }
    let alg = algorithm_of(map)?;
    check_purpose(map)?;
    check_algorithm(map, alg, allowed)?;
    Ok(ParsedKey {
        kid: key_id(map)?,
        alg,
        bytes: material(map, alg)?,
    })
}

/// The usable keys of a JWKS document and why each other entry was skipped.
#[derive(Debug)]
pub(crate) struct ParsedSet {
    pub(crate) keys: Vec<ParsedKey>,
    pub(crate) skipped: Vec<&'static str>,
}

/// With several keys a token names one by `kid`, so a single key without a `kid`
/// can never be chosen and is dropped; two of them make the document ambiguous.
fn drop_unnamed(set: &mut ParsedSet) -> Result<(), &'static str> {
    if set.keys.len() < 2 {
        return Ok(());
    }
    match set.keys.iter().filter(|key| key.kid.is_none()).count() {
        0 => Ok(()),
        1 => {
            set.keys.retain(|key| key.kid.is_some());
            set.skipped.push(Skip::Kid.reason());
            Ok(())
        }
        _ => Err("several keys without a kid"),
    }
}

/// A `kid` several keys share names none of them: the token could not say which
/// is meant, so those keys are dropped and the others stay usable.
fn drop_shared_kids(set: &mut ParsedSet) {
    let mut seen = std::collections::HashMap::new();
    for kid in set.keys.iter().filter_map(|key| key.kid.as_deref()) {
        *seen.entry(kid.to_owned()).or_insert(0_usize) += 1;
    }
    let before = set.keys.len();
    set.keys.retain(|key| {
        key.kid
            .as_deref()
            .is_none_or(|kid| seen.get(kid).copied() == Some(1))
    });
    if set.keys.len() != before {
        set.skipped.push(SHARED_KID);
    }
}

pub(crate) fn parse_jwks(
    document: &Map<String, Value>,
    allowed: &[Alg],
    max_keys: usize,
) -> Result<ParsedSet, &'static str> {
    let Some(Value::Array(entries)) = document.get("keys") else {
        return Err("the document has no keys array");
    };
    if entries.len() > max_keys {
        return Err("the document holds too many keys");
    }
    let mut set = ParsedSet {
        keys: Vec::new(),
        skipped: Vec::new(),
    };
    for entry in entries {
        let parsed = entry
            .as_object()
            .ok_or(Skip::Shape)
            .and_then(|map| parse_jwk(map, allowed));
        match parsed {
            Ok(key) => set.keys.push(key),
            Err(skip) => set.skipped.push(skip.reason()),
        }
    }
    drop_shared_kids(&mut set);
    drop_unnamed(&mut set)?;
    Ok(set)
}

fn allow_list(names: &[String]) -> PyResult<Vec<Alg>> {
    names
        .iter()
        .map(|name| match Alg::parse(name) {
            Some(alg) if alg.min_secret().is_none() => Ok(alg),
            _ => Err(PyValueError::new_err(
                "a JWK algorithm is RS256, ES256 or EdDSA",
            )),
        })
        .collect()
}

fn document_object(document: &[u8]) -> PyResult<Map<String, Value>> {
    if document.len() > MAX_DOCUMENT {
        return Err(PyValueError::new_err("the document is too large"));
    }
    jwt::object(document).map_err(|_| PyValueError::new_err("the document is not a JSON object"))
}

type JwkTuple = (Option<String>, String, Vec<u8>);

fn tuple(key: ParsedKey) -> JwkTuple {
    (key.kid, key.alg.name().to_owned(), key.bytes)
}

/// `(kid, algorithm, key bytes)` of one public JWK; `ValueError` says why not.
#[pyfunction]
#[pyo3(name = "_jwk_key")]
pub fn jwk_key(document: &[u8], allowed: Vec<String>) -> PyResult<JwkTuple> {
    let allowed = allow_list(&allowed)?;
    parse_jwk(&document_object(document)?, &allowed)
        .map(tuple)
        .map_err(|skip| PyValueError::new_err(skip.reason()))
}

/// The usable keys of a JWKS document and the reasons the others were skipped.
#[pyfunction]
#[pyo3(name = "_jwks_keys")]
pub fn jwks_keys(
    document: &[u8],
    allowed: Vec<String>,
    max_keys: usize,
) -> PyResult<(Vec<JwkTuple>, Vec<&'static str>)> {
    let allowed = allow_list(&allowed)?;
    let set = parse_jwks(
        &document_object(document)?,
        &allowed,
        max_keys.min(MAX_KEYS),
    )
    .map_err(PyValueError::new_err)?;
    Ok((set.keys.into_iter().map(tuple).collect(), set.skipped))
}

fn encoded(bytes: &[u8]) -> Value {
    Value::String(URL_SAFE_NO_PAD.encode(bytes))
}

fn named(members: &[(&str, Value)]) -> Map<String, Value> {
    members
        .iter()
        .map(|(name, value)| ((*name).to_owned(), value.clone()))
        .collect()
}

fn okp(public: &[u8]) -> Map<String, Value> {
    named(&[
        ("kty", "OKP".into()),
        ("crv", "Ed25519".into()),
        ("x", encoded(public)),
    ])
}

fn public_members(key: &jwt::Key) -> Option<Map<String, Value>> {
    match key.alg {
        Alg::Rs256 => rsa_parts(&key.bytes)
            .map(|(n, e)| named(&[("kty", "RSA".into()), ("n", encoded(n)), ("e", encoded(e))])),
        Alg::Es256 => es256_point(&key.bytes).then(|| {
            named(&[
                ("kty", "EC".into()),
                ("crv", "P-256".into()),
                ("x", encoded(&key.bytes[1..=COORDINATE])),
                ("y", encoded(&key.bytes[1 + COORDINATE..])),
            ])
        }),
        Alg::EdDsa if key.public => Some(okp(&key.bytes)),
        Alg::EdDsa => {
            let seed: [u8; COORDINATE] = key.bytes.as_slice().try_into().ok()?;
            Some(okp(SigningKey::from_bytes(&seed)
                .verifying_key()
                .as_bytes()))
        }
        _ => None,
    }
}

/// The public JWK, as JSON text, of an `RS256`, `ES256` or `EdDSA` key.
#[pyfunction]
#[pyo3(name = "_jwk_public")]
pub fn jwk_public(spec: KeySpec) -> PyResult<String> {
    let key = jwt::key_from(spec.0, &spec.1, spec.2, spec.3)?;
    let mut members =
        public_members(&key).ok_or_else(|| PyValueError::new_err("this key has no public JWK"))?;
    members.insert("alg".into(), key.alg.name().into());
    members.insert("use".into(), "sig".into());
    if let Some(kid) = key.kid {
        members.insert("kid".into(), kid.into());
    }
    Ok(Value::Object(members).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    const ALL: [Alg; 3] = [Alg::Rs256, Alg::Es256, Alg::EdDsa];
    const VECTORS: &str = include_str!("../../../tests/fixtures/jwt/rfc7515.json");

    fn vector(name: &str) -> Map<String, Value> {
        let all: Value = serde_json::from_str(VECTORS).unwrap();
        all[name]["jwk"].as_object().unwrap().clone()
    }

    fn with(name: &str, member: &str, value: Value) -> Map<String, Value> {
        let mut map = vector(name);
        map.insert(member.to_owned(), value);
        map
    }

    fn skip(map: &Map<String, Value>) -> Skip {
        parse_jwk(map, &ALL).unwrap_err()
    }

    fn ed_jwk(kid: Option<&str>) -> Map<String, Value> {
        let public = SigningKey::from_bytes(&[3; 32]).verifying_key();
        let mut map = okp(public.as_bytes());
        if let Some(kid) = kid {
            map.insert("kid".to_owned(), kid.into());
        }
        map
    }

    #[test]
    fn each_key_type_is_read_with_its_algorithm() {
        assert_eq!(parse_jwk(&vector("RS256"), &ALL).unwrap().alg, Alg::Rs256);
        let point = parse_jwk(&vector("ES256"), &ALL).unwrap();
        assert_eq!((point.alg, point.bytes.len()), (Alg::Es256, ES256_POINT));
        assert_eq!(parse_jwk(&ed_jwk(None), &ALL).unwrap().alg, Alg::EdDsa);
        let ops = with("RS256", "key_ops", serde_json::json!(["verify"]));
        assert!(parse_jwk(&ops, &ALL).is_ok());
    }

    #[test]
    fn unusable_keys_say_why() {
        for name in PRIVATE_MEMBERS {
            assert_eq!(skip(&with("RS256", name, "AQAB".into())), Skip::Private);
        }
        assert_eq!(skip(&with("RS256", "kty", "oct".into())), Skip::Kty);
        assert_eq!(skip(&with("ES256", "crv", "P-384".into())), Skip::Kty);
        assert_eq!(skip(&with("RS256", "use", "enc".into())), Skip::Use);
        assert_eq!(skip(&with("RS256", "use", Value::Null)), Skip::Use);
        let ops = with("RS256", "key_ops", serde_json::json!(["sign"]));
        assert_eq!(skip(&ops), Skip::Use);
        assert_eq!(skip(&with("RS256", "alg", "HS256".into())), Skip::Algorithm);
        assert_eq!(skip(&with("RS256", "alg", "ES256".into())), Skip::Algorithm);
        assert_eq!(skip(&with("RS256", "alg", Value::Null)), Skip::Algorithm);
        assert_eq!(
            parse_jwk(&vector("RS256"), &[Alg::Es256]).unwrap_err(),
            Skip::Algorithm
        );
        for kid in [
            Value::from(""),
            Value::from("é"),
            Value::from("a".repeat(256)),
            Value::from(7),
        ] {
            assert_eq!(skip(&with("RS256", "kid", kid)), Skip::Kid);
        }
    }

    #[test]
    fn badly_encoded_or_sized_members_are_refused() {
        assert_eq!(
            skip(&with("RS256", "n", "not base64!".into())),
            Skip::Encoding
        );
        assert_eq!(skip(&with("RS256", "n", "AQAB==".into())), Skip::Encoding);
        assert_eq!(skip(&with("RS256", "e", 65537.into())), Skip::Encoding);
        assert_eq!(skip(&with("ES256", "x", "AQAB".into())), Skip::Size);
        assert_eq!(skip(&with("RS256", "n", "AQAB".into())), Skip::Size);
        assert_eq!(skip(&with("RS256", "e", "AQ".into())), Skip::Size);
        assert_eq!(skip(&with("RS256", "e", "".into())), Skip::Size);
        // The identity point: a weak Ed25519 key.
        let mut weak = [0u8; 32];
        weak[0] = 1;
        let mut map = ed_jwk(None);
        map.insert("x".to_owned(), encoded(&weak));
        assert_eq!(skip(&map), Skip::Key);
    }

    #[test]
    fn leading_zero_octets_of_integers_are_removed() {
        let n = member(&vector("RS256"), "n").unwrap();
        let padded = with("RS256", "n", encoded(&[&[0u8][..], &n].concat()));
        assert_eq!(
            parse_jwk(&padded, &ALL).unwrap(),
            parse_jwk(&vector("RS256"), &ALL).unwrap()
        );
    }

    #[test]
    fn rsa_bounds_match_what_the_verifier_accepts() {
        let odd = |length: usize, first: u8| {
            let mut n = vec![0xff; length];
            n[0] = first;
            n
        };
        let e = [1u8, 0, 1];
        assert!(rsa_material(&odd(256, 0x80), &e).is_some());
        assert!(rsa_material(&odd(1024, 0xff), &e).is_some());
        assert!(rsa_material(&odd(128, 0xff), &e).is_none()); // 1024 bits
        assert!(rsa_material(&odd(256, 0x7f), &e).is_none()); // 2047 bits
        assert!(rsa_material(&odd(1025, 0x01), &e).is_none()); // 8193 bits
        let mut even = odd(256, 0x80);
        even[255] = 0;
        assert!(rsa_material(&even, &e).is_none());
        let n = odd(256, 0x80);
        for refused in [
            &[1u8][..],
            &[4],
            &[1, 0, 0],
            &[0, 3],
            &[2, 0, 0, 0, 1],
            &[1, 0, 0, 0, 0, 1],
        ] {
            assert!(rsa_material(&n, refused).is_none(), "{refused:?}");
        }
        assert!(rsa_material(&n, &[3]).is_some());
        assert!(rsa_material(&n, &[1, 0xff, 0xff, 0xff, 0xff]).is_some());
        for broken in [&[][..], &[0], &[0, 0], &[1, 0, 1]] {
            assert!(rsa_parts(broken).is_none());
        }
    }

    #[test]
    fn documents_are_checked_as_a_whole() {
        let document = |keys: Value| {
            serde_json::json!({ "keys": keys })
                .as_object()
                .unwrap()
                .clone()
        };
        assert!(parse_jwks(&Map::new(), &ALL, 4).is_err());
        assert!(parse_jwks(&document(1.into()), &ALL, 4).is_err());
        let named = |kid| Value::Object(ed_jwk(kid));
        let two = document(serde_json::json!([named(Some("a")), named(Some("b"))]));
        assert!(parse_jwks(&two, &ALL, 1).is_err());
        assert_eq!(parse_jwks(&two, &ALL, 2).unwrap().keys.len(), 2);
        let same = document(serde_json::json!([named(Some("a")), named(Some("a"))]));
        let set = parse_jwks(&same, &ALL, 4).unwrap();
        assert!(set.keys.is_empty());
        assert_eq!(set.skipped, [SHARED_KID]);
        let rest = document(serde_json::json!([
            named(Some("a")),
            named(Some("a")),
            named(Some("b"))
        ]));
        let set = parse_jwks(&rest, &ALL, 4).unwrap();
        assert_eq!(set.keys.len(), 1);
        assert_eq!(set.keys[0].kid.as_deref(), Some("b"));
        let unnamed = document(serde_json::json!([named(None), named(None)]));
        assert!(parse_jwks(&unnamed, &ALL, 4).is_err());
        let mixed = document(serde_json::json!([named(None), named(Some("a")), 5]));
        let set = parse_jwks(&mixed, &ALL, 4).unwrap();
        assert_eq!(set.keys.len(), 1);
        assert_eq!(set.skipped, [Skip::Shape.reason(), Skip::Kid.reason()]);
    }

    #[test]
    fn a_public_jwk_reads_back_as_the_same_key() {
        for name in ["RS256", "ES256"] {
            let key = parse_jwk(&vector(name), &ALL).unwrap();
            let spec = (
                Some("k".to_owned()),
                name.to_owned(),
                key.bytes.clone(),
                true,
            );
            let text = jwk_public(spec).unwrap();
            let again = parse_jwk(&jwt::object(text.as_bytes()).unwrap(), &ALL).unwrap();
            assert_eq!((again.bytes, again.kid.as_deref()), (key.bytes, Some("k")));
        }
        let seed = jwk_public((None, "EdDSA".to_owned(), vec![3; 32], false)).unwrap();
        let again = parse_jwk(&jwt::object(seed.as_bytes()).unwrap(), &ALL).unwrap();
        assert_eq!(again, parse_jwk(&ed_jwk(None), &ALL).unwrap());
    }
}
