#![no_main]

use libfuzzer_sys::fuzz_target;

// A JWKS document comes from a remote identity provider: reading it must never
// panic, whatever the bytes.
fuzz_target!(|input: &[u8]| {
    native::fuzzing::jwks_document(input);
});
