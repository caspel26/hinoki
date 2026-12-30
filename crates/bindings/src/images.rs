//! Check an uploaded picture and write it back as PNG. The pixel count is
//! bounded from the header, before any pixel is decoded, and so is every buffer
//! made from it: a call takes a few times `max_pixels` x 4 bytes at most.

use std::io::Cursor;

use image::codecs::png::PngEncoder;
use image::imageops::FilterType;
use image::metadata::Orientation;
use image::{
    DynamicImage, ImageDecoder, ImageEncoder, ImageFormat, ImageReader, Limits, RgbaImage,
};
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

/// The largest colour profile carried over to the PNG.
const MAX_PROFILE: usize = 4 << 20;

/// What one call accepts: each side, and the pixels of any picture it builds.
#[derive(Clone, Copy)]
pub struct Bounds {
    side: u32,
    pixels: u64,
}

impl Bounds {
    fn check(self, width: u32, height: u32) -> Result<(), Failure> {
        let fits = u64::from(width) * u64::from(height) <= self.pixels;
        fits.then_some(()).ok_or(Failure::TooLarge)
    }
}

#[derive(Debug, PartialEq)]
enum Failure {
    Invalid,
    TooLarge,
}

impl From<Failure> for PyErr {
    fn from(failure: Failure) -> Self {
        match failure {
            Failure::Invalid => PyValueError::new_err("not a readable image"),
            Failure::TooLarge => PyOverflowError::new_err("the image is too large"),
        }
    }
}

fn format_of(content: &[u8]) -> Result<(ImageFormat, &'static str), Failure> {
    match image::guess_format(content) {
        Ok(ImageFormat::Png) => Ok((ImageFormat::Png, "PNG")),
        Ok(ImageFormat::Jpeg) => Ok((ImageFormat::Jpeg, "JPEG")),
        Ok(ImageFormat::Gif) => Ok((ImageFormat::Gif, "GIF")),
        Ok(ImageFormat::WebP) => Ok((ImageFormat::WebP, "WEBP")),
        Ok(ImageFormat::Bmp) => Ok((ImageFormat::Bmp, "BMP")),
        _ => Err(Failure::Invalid),
    }
}

/// Where the next marker starts inside entropy-coded data: `FF` before a byte
/// that is neither stuffing, a restart marker nor fill.
fn after_scan(data: &[u8]) -> Option<usize> {
    data.windows(2)
        .position(|pair| pair[0] == 0xff && !matches!(pair[1], 0x00 | 0xd0..=0xd7 | 0xff))
}

/// The JPEG decoder fills a cut file with grey instead of failing, so follow the
/// segments to the end marker. What comes after it is ignored.
fn jpeg_ends(content: &[u8]) -> bool {
    let mut rest = content.get(2..).unwrap_or_default();
    loop {
        let Some(start) = rest.iter().position(|byte| *byte == 0xff) else {
            return false;
        };
        rest = &rest[start..];
        let code = rest.iter().position(|byte| *byte != 0xff);
        let Some(at) = code else { return false };
        let marker = rest[at];
        rest = &rest[at + 1..];
        match marker {
            0xd9 => return true,
            0x00 | 0x01 | 0xd0..=0xd8 => {}
            _ => match jpeg_segment(rest, marker) {
                Some(next) => rest = next,
                None => return false,
            },
        }
    }
}

/// What follows the segment of `marker`, its scan data included.
fn jpeg_segment(rest: &[u8], marker: u8) -> Option<&[u8]> {
    let length = usize::from(u16::from_be_bytes(rest.get(..2)?.try_into().ok()?));
    let after = rest.get(length.max(2)..)?;
    if marker != 0xda {
        return Some(after);
    }
    Some(&after[after_scan(after)?..])
}

/// Every chunk the RIFF header announces is there. The decoder can do with
/// less, and trusts a chunk's size when it reserves memory for it.
fn webp_ends(content: &[u8]) -> bool {
    let size = |at: usize| {
        let bytes: [u8; 4] = content.get(at..at + 4)?.try_into().ok()?;
        usize::try_from(u32::from_le_bytes(bytes)).ok()
    };
    let Some(end) = size(4).and_then(|length| length.checked_add(8)) else {
        return false;
    };
    let mut at = 12;
    while at + 8 <= end {
        let Some(length) = size(at + 4) else {
            return false;
        };
        at = at.saturating_add(8 + length + (length & 1));
    }
    at <= end.saturating_add(1) && end <= content.len()
}

/// The last byte, padding aside, is the trailer: a cut file can hold a part of
/// its first frame, which the decoder fills.
fn gif_ends(content: &[u8]) -> bool {
    content.iter().rev().find(|byte| **byte != 0) == Some(&0x3b)
}

/// Whether the file is all there, for the decoders that accept a part of one.
fn is_whole(format: ImageFormat, content: &[u8]) -> bool {
    match format {
        ImageFormat::Jpeg => jpeg_ends(content),
        ImageFormat::WebP => webp_ends(content),
        ImageFormat::Gif => gif_ends(content),
        _ => true,
    }
}

/// A decoded picture and the RGB colour profile it came with.
struct Decoded {
    picture: DynamicImage,
    name: &'static str,
    profile: Option<Vec<u8>>,
}

/// A profile for RGB data; a CMYK or grey one would mislabel the output.
fn rgb_profile(profile: Option<Vec<u8>>) -> Option<Vec<u8>> {
    profile.filter(|data| data.len() <= MAX_PROFILE && data.get(16..20) == Some(b"RGB "))
}

fn decode(content: &[u8], bounds: Bounds, orient: bool) -> Result<Decoded, Failure> {
    let (format, name) = format_of(content)?;
    if !is_whole(format, content) {
        return Err(Failure::Invalid);
    }
    let mut reader = ImageReader::with_format(Cursor::new(content), format);
    let mut limits = Limits::default();
    // 16 bit RGBA of the largest accepted picture.
    limits.max_alloc = Some(bounds.pixels.saturating_mul(8));
    reader.limits(limits);
    let mut decoder = reader.into_decoder().map_err(|_| Failure::Invalid)?;
    let (width, height) = decoder.dimensions();
    if width.max(height) > bounds.side {
        return Err(Failure::TooLarge);
    }
    bounds.check(width, height)?;
    if width == 0 || height == 0 {
        return Err(Failure::Invalid);
    }
    let orientation = match orient {
        true => decoder.orientation().map_err(|_| Failure::Invalid)?,
        false => Orientation::NoTransforms,
    };
    let profile = rgb_profile(decoder.icc_profile().ok().flatten());
    let mut picture = DynamicImage::from_decoder(decoder).map_err(|_| Failure::Invalid)?;
    picture.apply_orientation(orientation);
    Ok(Decoded {
        picture,
        name,
        profile,
    })
}

/// `picture` centred on a transparent white square.
fn squared(picture: DynamicImage, bounds: Bounds) -> Result<DynamicImage, Failure> {
    let side = picture.width().max(picture.height());
    bounds.check(side, side)?;
    let picture = picture.into_rgba8();
    let mut canvas = RgbaImage::from_pixel(side, side, image::Rgba([255, 255, 255, 0]));
    let left = i64::from((side - picture.width()) / 2);
    let top = i64::from((side - picture.height()) / 2);
    image::imageops::replace(&mut canvas, &picture, left, top);
    Ok(DynamicImage::ImageRgba8(canvas))
}

/// Colour times alpha, so that filtering does not bleed the colour of
/// transparent pixels into visible ones; `undo` divides it back.
fn premultiply(picture: &mut RgbaImage, undo: bool) {
    for pixel in picture.pixels_mut() {
        let alpha = u32::from(pixel[3]);
        for channel in 0..3 {
            let value = u32::from(pixel[channel]);
            let scaled = match (undo, alpha) {
                (false, _) => (value * alpha + 127) / 255,
                (true, 0) => 0,
                (true, _) => (value * 255 + alpha / 2) / alpha,
            };
            pixel[channel] = u8::try_from(scaled).unwrap_or(u8::MAX);
        }
    }
}

/// `picture` with its longest side made `longest`, the other at least 1.
fn resized(picture: DynamicImage, longest: u32, bounds: Bounds) -> Result<DynamicImage, Failure> {
    let side = u64::from(picture.width().max(picture.height()));
    let scaled = |length: u32| {
        let value = u64::from(length) * u64::from(longest) / side;
        u32::try_from(value).unwrap_or(longest).max(1)
    };
    let (width, height) = (scaled(picture.width()), scaled(picture.height()));
    bounds.check(width, height)?;
    let resize = |source: &DynamicImage| source.resize_exact(width, height, FilterType::Lanczos3);
    if !picture.color().has_alpha() {
        return Ok(resize(&picture));
    }
    let mut source = picture.into_rgba8();
    premultiply(&mut source, false);
    let mut result = resize(&DynamicImage::ImageRgba8(source)).into_rgba8();
    premultiply(&mut result, true);
    Ok(DynamicImage::ImageRgba8(result))
}

fn png(
    content: &[u8],
    bounds: Bounds,
    orient: bool,
    longest: Option<u32>,
    square: bool,
) -> Result<Vec<u8>, Failure> {
    let Decoded {
        mut picture,
        profile,
        ..
    } = decode(content, bounds, orient)?;
    if square {
        picture = squared(picture, bounds)?;
    }
    if let Some(longest) = longest {
        picture = resized(picture, longest, bounds)?;
    }
    let picture = match picture.color().has_alpha() {
        true => DynamicImage::ImageRgba8(picture.into_rgba8()),
        false => DynamicImage::ImageRgb8(picture.into_rgb8()),
    };
    written(&picture, profile)
}

fn written(picture: &DynamicImage, profile: Option<Vec<u8>>) -> Result<Vec<u8>, Failure> {
    let mut out = Vec::new();
    let mut encoder = PngEncoder::new(&mut out);
    if let Some(profile) = profile {
        encoder
            .set_icc_profile(profile)
            .map_err(|_| Failure::Invalid)?;
    }
    picture
        .write_with_encoder(encoder)
        .map_err(|_| Failure::Invalid)?;
    Ok(out)
}

/// `(format, width, height)` of a picture that decodes.
#[pyfunction]
pub fn image_info(
    py: Python<'_>,
    content: Vec<u8>,
    max_side: u32,
    max_pixels: u64,
    orient: bool,
) -> PyResult<(&'static str, u32, u32)> {
    let bounds = Bounds {
        side: max_side,
        pixels: max_pixels,
    };
    let info = py.detach(move || {
        decode(&content, bounds, orient)
            .map(|found| (found.name, found.picture.width(), found.picture.height()))
    })?;
    Ok(info)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn image_png<'py>(
    py: Python<'py>,
    content: Vec<u8>,
    max_side: u32,
    max_pixels: u64,
    orient: bool,
    longest: Option<u32>,
    square: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let bounds = Bounds {
        side: max_side,
        pixels: max_pixels,
    };
    let out = py.detach(move || png(&content, bounds, orient, longest, square))?;
    Ok(PyBytes::new(py, &out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_jpeg_must_end_after_its_scan() {
        // start, one scan header of length 2, data, stuffing, restart, end
        let whole = [
            0xff, 0xd8, 0xff, 0xda, 0, 2, 1, 0xff, 0, 0xff, 0xd0, 0xff, 0xd9,
        ];
        assert!(jpeg_ends(&whole));
        assert!(jpeg_ends(&[&whole[..], &[0xff, 0xda, 0, 9, 1]].concat()));
        assert!(!jpeg_ends(&whole[..whole.len() - 2]));
        assert!(!jpeg_ends(&[0xff, 0xd8]));
        // an end marker inside a segment is not the end
        assert!(!jpeg_ends(&[0xff, 0xd8, 0xff, 0xe1, 0, 4, 0xff, 0xd9]));
    }

    #[test]
    fn webp_and_gif_must_be_whole() {
        assert!(webp_ends(b"RIFF\x0e\0\0\0WEBPEXIF\x02\0\0\0ab"));
        assert!(!webp_ends(b"RIFF\x0e\0\0\0WEBPEXIF\xff\xff\xff\xffab"));
        assert!(!webp_ends(b"RIFF\x0f\0\0\0WEBPEXIF\x02\0\0\0ab"));
        assert!(!webp_ends(b"RIFF"));
        assert!(gif_ends(b"GIF89a;\0\0"));
        assert!(!gif_ends(b"GIF89a"));
    }

    #[test]
    fn transparent_pixels_do_not_colour_their_neighbours() {
        let mut picture = RgbaImage::from_pixel(2, 1, image::Rgba([255, 255, 255, 0]));
        picture.put_pixel(0, 0, image::Rgba([200, 0, 0, 255]));
        let bounds = Bounds { side: 4, pixels: 4 };
        let out = resized(DynamicImage::ImageRgba8(picture), 1, bounds)
            .unwrap()
            .into_rgba8();
        assert_eq!(out.get_pixel(0, 0).0[1], 0);
    }
}
