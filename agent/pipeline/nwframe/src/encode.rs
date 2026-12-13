//! Snapshot encoding: boxes and labels drawn on a copy of the frame
//! (event_packager._annotate_frame), lossy WebP (libwebp, the same encoder
//! cv2.imencode uses) and JPEG.

use font8x8::legacy::BASIC_LEGACY;

pub const BOX_BGR: [u8; 3] = [30, 144, 255];
const TEXT_BGR: [u8; 3] = [255, 255, 255];

fn fill(img: &mut [u8], w: usize, h: usize, x1: i64, y1: i64, x2: i64, y2: i64, c: [u8; 3]) {
    let (x1, x2) = (x1.max(0) as usize, (x2.min(w as i64 - 1)).max(-1));
    let (y1, y2) = (y1.max(0) as usize, (y2.min(h as i64 - 1)).max(-1));
    if x2 < 0 || y2 < 0 {
        return;
    }
    let (x2, y2) = (x2 as usize, y2 as usize);
    for y in y1..=y2 {
        for x in x1..=x2 {
            let i = (y * w + x) * 3;
            img[i..i + 3].copy_from_slice(&c);
        }
    }
}

/// Rectangle outline, `thickness` px, centred on the box edge like cv2.rectangle.
pub fn rect(img: &mut [u8], w: usize, h: usize, x1: i64, y1: i64, x2: i64, y2: i64, c: [u8; 3], thickness: i64) {
    let a = thickness / 2;
    let b = thickness - 1 - a;
    fill(img, w, h, x1 - a, y1 - a, x2 + b, y1 + b, c);
    fill(img, w, h, x1 - a, y2 - a, x2 + b, y2 + b, c);
    fill(img, w, h, x1 - a, y1 - a, x1 + b, y2 + b, c);
    fill(img, w, h, x2 - a, y1 - a, x2 + b, y2 + b, c);
}

pub const GLYPH: i64 = 8;

/// 8x8 bitmap text with its top-left corner at (x, y).
pub fn text(img: &mut [u8], w: usize, h: usize, x: i64, y: i64, s: &str, c: [u8; 3]) {
    for (n, ch) in s.chars().enumerate() {
        let code = ch as usize;
        let glyph = if code < 128 { BASIC_LEGACY[code] } else { BASIC_LEGACY[b'?' as usize] };
        for (gy, bits) in glyph.iter().enumerate() {
            for gx in 0..8 {
                if bits & (1 << gx) != 0 {
                    let (px, py) = (x + n as i64 * GLYPH + gx, y + gy as i64);
                    if px >= 0 && py >= 0 && (px as usize) < w && (py as usize) < h {
                        let i = (py as usize * w + px as usize) * 3;
                        img[i..i + 3].copy_from_slice(&c);
                    }
                }
            }
        }
    }
}

/// Boxes with a filled label tab above each, in place.
pub fn annotate(img: &mut [u8], w: usize, h: usize, boxes: &[(i64, i64, i64, i64, String)]) {
    for (x1, y1, x2, y2, label) in boxes {
        rect(img, w, h, *x1, *y1, *x2, *y2, BOX_BGR, 2);
        let tw = label.chars().count() as i64 * GLYPH;
        fill(img, w, h, *x1, y1 - GLYPH - 8, x1 + tw + 4, *y1, BOX_BGR);
        text(img, w, h, x1 + 2, y1 - GLYPH - 4, label, TEXT_BGR);
    }
}

fn to_rgb(bgr: &[u8]) -> Vec<u8> {
    let mut rgb = Vec::with_capacity(bgr.len());
    for p in bgr.chunks_exact(3) {
        rgb.extend_from_slice(&[p[2], p[1], p[0]]);
    }
    rgb
}

pub fn webp(bgr: &[u8], w: usize, h: usize, quality: f32) -> Vec<u8> {
    let rgb = to_rgb(bgr);
    webp::Encoder::from_rgb(&rgb, w as u32, h as u32).encode(quality).to_vec()
}

pub fn jpeg(bgr: &[u8], w: usize, h: usize, quality: u8) -> Vec<u8> {
    crate::core::ClipRing::encode(bgr, w, h, quality)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn draws_and_encodes() {
        let (w, h) = (64usize, 48usize);
        let mut img = vec![0u8; w * h * 3];
        annotate(&mut img, w, h, &[(10, 20, 40, 40, "person 90%".into())]);
        // Box edge pixel is the box colour; label tab sits above y1.
        let i = (30 * w + 10) * 3;
        assert_eq!(&img[i..i + 3], &BOX_BGR);
        assert!(img.chunks_exact(3).any(|p| p == TEXT_BGR));
        let out = webp(&img, w, h, 85.0);
        assert_eq!(&out[0..4], b"RIFF");
        assert_eq!(&out[8..12], b"WEBP");
        assert_eq!(&jpeg(&img, w, h, 80)[0..2], &[0xFF, 0xD8]);
    }
}
