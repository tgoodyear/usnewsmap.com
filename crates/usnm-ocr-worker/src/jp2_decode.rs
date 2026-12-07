//! Decoding a JP2 in the worker, for the pages whose JP2 crashes the engine
//! (#2134).
//!
//! Tesseract 5.5.0 dies with SIGFPE in its own JPEG 2000 path on some intact
//! JP2s, and reads the same page once it is a PNG. [`to_png`] decodes the
//! JP2 with `hayro-jpeg2000` (pure Rust, so the same code runs in the Linux
//! images and the native Windows, macOS and Linux builds) and writes a PNG
//! for the engine, which is cheaper than a request to LoC for the page's
//! IIIF JPEG and reads the lossless pixels.

use anyhow::{ensure, Context};
use image::codecs::png::{CompressionType, FilterType, PngEncoder};
use image::{ExtendedColorType, ImageEncoder};

/// The most pixels decoded. LoC's scans are under 100 million; the cap keeps a
/// corrupt header from asking for gigabytes.
const MAX_PIXELS: u64 = 400_000_000;

/// `jp2` decoded and written as a PNG: 8-bit grey for a one-channel image,
/// else 8-bit RGB. An alpha channel is dropped.
pub fn to_png(jp2: &[u8]) -> anyhow::Result<Vec<u8>> {
    let image = hayro_jpeg2000::Image::new(jp2, &hayro_jpeg2000::DecodeSettings::default())
        .map_err(|e| anyhow::anyhow!("decoding the JP2: {e}"))?;
    let (w, h) = (image.width(), image.height());
    ensure!(
        w > 0 && h > 0 && u64::from(w) * u64::from(h) <= MAX_PIXELS,
        "the JP2 is {w}x{h}"
    );
    let colors = usize::from(image.color_space().num_channels());
    let stride = colors + usize::from(image.has_alpha());
    ensure!(
        matches!(colors, 1 | 3),
        "the JP2 has {colors} colour channels"
    );
    let mut ctx = hayro_jpeg2000::DecoderContext::default();
    let decoded = image
        .decode(&mut ctx)
        .map_err(|e| anyhow::anyhow!("decoding the JP2: {e}"))?;
    let data = decoded.data_u8();
    let pixels = w as usize * h as usize;
    ensure!(
        data.len() == pixels * stride,
        "decoded JP2 has {} bytes for {w}x{h} with {stride} channels",
        data.len()
    );
    let packed: Vec<u8>;
    let samples: &[u8] = if stride == colors {
        &data
    } else {
        packed = data
            .chunks_exact(stride)
            .flat_map(|p| p[..colors].iter().copied())
            .collect();
        &packed
    };
    let kind = if colors == 1 {
        ExtendedColorType::L8
    } else {
        ExtendedColorType::Rgb8
    };
    let mut png = Vec::new();
    // Fast: the file is read once by the engine, then deleted with the scratch dir.
    PngEncoder::new_with_quality(&mut png, CompressionType::Fast, FilterType::Adaptive)
        .write_image(samples, w, h, kind)
        .context("writing the PNG")?;
    Ok(png)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A 60 by 40 grey JP2 (lossless, `opj_compress`), black where x is 10 to 49 and y 10 to 29.
    const JP2: &[u8] = include_bytes!("../testdata/line-60x40.jp2");

    #[test]
    fn a_grey_jp2_becomes_a_png_with_the_same_pixels() {
        let png = to_png(JP2).unwrap();
        let img = image::load_from_memory_with_format(&png, image::ImageFormat::Png).unwrap();
        let grey = img.as_luma8().expect("8-bit grey");
        assert_eq!(grey.dimensions(), (60, 40));
        for (x, y, p) in grey.enumerate_pixels() {
            let black = (10..50).contains(&x) && (10..30).contains(&y);
            assert_eq!(p.0[0], if black { 0 } else { 255 }, "({x}, {y})");
        }
    }

    #[test]
    fn bytes_that_are_not_a_jp2_are_an_error() {
        assert!(to_png(b"jp2 exit 136").is_err());
        assert!(to_png(&JP2[..JP2.len() / 2]).is_err());
    }
}
