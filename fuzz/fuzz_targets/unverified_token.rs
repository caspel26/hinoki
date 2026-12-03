#![no_main]

use libfuzzer_sys::fuzz_target;

// A bearer token is read before its signature is checked, to choose keys: that
// reading must never panic, whatever the client sent.
fuzz_target!(|input: &str| {
    native::fuzzing::unverified_token(input);
});
