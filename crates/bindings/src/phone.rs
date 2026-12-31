//! Parsing and validation of phone numbers with libphonenumber's rules and
//! metadata, loaded on first use.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rlibphonenumber::enums::Region;
use rlibphonenumber::PHONE_NUMBER_UTIL;

/// libphonenumber's own bound on the text it reads.
const MAX_INPUT: usize = 250;

/// `(country_code, national_number, valid)`, or `None` when the text is not a
/// phone number. Leading zeros that are part of the number are kept.
fn parse(number: &str, region: Option<Region>) -> Option<(i32, String, bool)> {
    if number.len() > MAX_INPUT {
        return None;
    }
    let found = PHONE_NUMBER_UTIL.parse(number, region).ok()?;
    let zeros = match found.italian_leading_zero {
        Some(true) => found.number_of_leading_zeros.unwrap_or(1).max(1),
        _ => 0,
    };
    let zeros = "0".repeat(usize::try_from(zeros).unwrap_or_default());
    let national = format!("{zeros}{}", found.national_number);
    Some((found.country_code, national, found.is_valid()))
}

/// Country codes of places that have no phone numbers of their own.
const WITHOUT_NUMBERS: [&str; 7] = ["AQ", "BV", "GS", "HM", "PN", "TF", "UM"];

#[pyfunction]
#[pyo3(signature = (number, region=None))]
pub fn phone_parse(number: &str, region: Option<&str>) -> PyResult<Option<(i32, String, bool)>> {
    let region = region
        .filter(|name| !WITHOUT_NUMBERS.contains(name))
        .map(|name| {
            name.parse::<Region>()
                .ok()
                .filter(|found| {
                    PHONE_NUMBER_UTIL
                        .get_country_code_for_region(*found)
                        .is_some()
                })
                .ok_or_else(|| PyValueError::new_err("a region is a two letter country code"))
        })
        .transpose()?;
    Ok(parse(number, region))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn leading_zeros_stay_in_the_national_number() {
        let (code, national, _) = parse("+39 06 1234 5678", None).unwrap();
        assert_eq!((code, national.as_str()), (39, "0612345678"));
        assert_eq!(parse(&"1".repeat(MAX_INPUT + 1), None), None);
    }
}
