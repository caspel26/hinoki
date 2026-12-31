//! The module matrix of a QR code. Drawing is Python's: applications style it.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use qrcodegen::{QrCode, QrCodeEcc};

/// Neither message holds the data, which may be a secret.
const TOO_LONG: &str = "the data does not fit in a QR code at this level";
/// More than any level holds; refused before the encoder reads it.
const MAX_DATA: usize = 8_000;

fn level_of(name: &str) -> PyResult<QrCodeEcc> {
    match name {
        "L" => Ok(QrCodeEcc::Low),
        "M" => Ok(QrCodeEcc::Medium),
        "Q" => Ok(QrCodeEcc::Quartile),
        "H" => Ok(QrCodeEcc::High),
        _ => Err(PyValueError::new_err("a QR level is L, M, Q or H")),
    }
}

fn level_name(level: QrCodeEcc) -> &'static str {
    match level {
        QrCodeEcc::Low => "L",
        QrCodeEcc::Medium => "M",
        QrCodeEcc::Quartile => "Q",
        QrCodeEcc::High => "H",
    }
}

/// `(size, level, modules)`: one byte per module, row by row, 1 for dark. Text
/// picks the numeric, alphanumeric or byte mode; bytes are always byte mode.
fn matrix(code: &QrCode) -> (i32, &'static str, Vec<u8>) {
    let size = code.size();
    let modules = (0..size)
        .flat_map(|y| (0..size).map(move |x| u8::from(code.get_module(x, y))))
        .collect();
    (size, level_name(code.error_correction_level()), modules)
}

fn packed<'py>(py: Python<'py>, code: &QrCode) -> (i32, &'static str, Bound<'py, PyBytes>) {
    let (size, level, modules) = matrix(code);
    (size, level, PyBytes::new(py, &modules))
}

#[pyfunction]
pub fn qr_text<'py>(
    py: Python<'py>,
    text: &str,
    level: &str,
) -> PyResult<(i32, &'static str, Bound<'py, PyBytes>)> {
    let level = level_of(level)?;
    if text.len() > MAX_DATA {
        return Err(PyValueError::new_err(TOO_LONG));
    }
    let code = QrCode::encode_text(text, level).map_err(|_| PyValueError::new_err(TOO_LONG))?;
    Ok(packed(py, &code))
}

#[pyfunction]
pub fn qr_bytes<'py>(
    py: Python<'py>,
    data: &[u8],
    level: &str,
) -> PyResult<(i32, &'static str, Bound<'py, PyBytes>)> {
    let level = level_of(level)?;
    if data.len() > MAX_DATA {
        return Err(PyValueError::new_err(TOO_LONG));
    }
    let code = QrCode::encode_binary(data, level).map_err(|_| PyValueError::new_err(TOO_LONG))?;
    Ok(packed(py, &code))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_matrix_is_square_and_boosts_the_level() {
        let code = QrCode::encode_text("1", QrCodeEcc::Low).unwrap();
        let (size, level, modules) = matrix(&code);
        assert_eq!((size, level, modules.len()), (21, "H", 441));
        assert_eq!(&modules[..7], &[1; 7]); // the top of a finder pattern
    }
}
