//! `stripes-v2` appearance vector (reid.stripes_vector): area resize to
//! 64x128, centre 70% of the width, six stripes of hue/saturation colour,
//! brightness and gradient-orientation histograms, Hellinger, weighted, L2.
//! Integer HSV and grey follow OpenCV's fixed-point formulas so the vector
//! matches the Python one to float rounding.

pub const CROP_W: usize = 64;
pub const CROP_H: usize = 128;
const STRIPES: usize = 6;
const H_BINS: usize = 16;
const S_BINS: usize = 4;
const V_BINS: usize = 8;
const G_BINS: usize = 8;
const W_COLOUR: f32 = 1.0;
const W_LIGHT: f32 = 0.35;
const W_TEXTURE: f32 = 0.5;
pub const LEN: usize = STRIPES * (H_BINS * S_BINS + V_BINS + G_BINS);

/// Per-axis (source index, weight) lists for cv2.resize INTER_AREA.
fn area_axis(src: usize, dst: usize, downscale_both: bool) -> Vec<Vec<(usize, f64)>> {
    let scale = src as f64 / dst as f64;
    if downscale_both {
        (0..dst)
            .map(|d| {
                let (a, b) = (d as f64 * scale, (d as f64 + 1.0) * scale);
                let mut w = Vec::new();
                let mut k = a.floor() as usize;
                while (k as f64) < b && k < src {
                    let ov = (b.min(k as f64 + 1.0) - a.max(k as f64)).max(0.0);
                    if ov > 1e-12 {
                        w.push((k, ov / scale));
                    }
                    k += 1;
                }
                w
            })
            .collect()
    } else {
        // OpenCV's generic path for INTER_AREA when enlarging.
        let inv = dst as f64 / src as f64;
        (0..dst)
            .map(|d| {
                let sx = (d as f64 * scale).floor() as isize;
                let mut fx = (d as f64 + 1.0) - (sx as f64 + 1.0) * inv;
                fx = if fx <= 0.0 { 0.0 } else { fx - fx.floor() };
                let s0 = sx.clamp(0, src as isize - 1) as usize;
                let s1 = (sx + 1).clamp(0, src as isize - 1) as usize;
                vec![(s0, 1.0 - fx), (s1, fx)]
            })
            .collect()
    }
}

/// BGR crop (w x h) -> BGR 64x128.
pub fn resize_area(bgr: &[u8], w: usize, h: usize) -> Vec<u8> {
    let down = w >= CROP_W && h >= CROP_H;
    let xs = area_axis(w, CROP_W, down);
    let ys = area_axis(h, CROP_H, down);
    let mut tmp = vec![0f64; h * CROP_W * 3];
    for y in 0..h {
        for (dx, ws) in xs.iter().enumerate() {
            for c in 0..3 {
                tmp[(y * CROP_W + dx) * 3 + c] = ws.iter().map(|&(k, wt)| bgr[(y * w + k) * 3 + c] as f64 * wt).sum();
            }
        }
    }
    let mut out = vec![0u8; CROP_W * CROP_H * 3];
    for (dy, ws) in ys.iter().enumerate() {
        for dx in 0..CROP_W {
            for c in 0..3 {
                let v: f64 = ws.iter().map(|&(k, wt)| tmp[(k * CROP_W + dx) * 3 + c] * wt).sum();
                out[(dy * CROP_W + dx) * 3 + c] = v.round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    out
}

/// cv2.COLOR_BGR2HSV for 8-bit (H 0-179), OpenCV's integer formula.
pub fn hsv(b: u8, g: u8, r: u8) -> (u8, u8, u8) {
    const SHIFT: i32 = 12;
    let (b, g, r) = (b as i32, g as i32, r as i32);
    let v = b.max(g).max(r);
    let vmin = b.min(g).min(r);
    let diff = v - vmin;
    let sdiv = if v == 0 { 0 } else { ((255 << SHIFT) as f64 / v as f64).round() as i32 };
    let hdiv = if diff == 0 { 0 } else { ((180 << SHIFT) as f64 / (6.0 * diff as f64)).round() as i32 };
    let s = (diff * sdiv + (1 << (SHIFT - 1))) >> SHIFT;
    let vr = if v == r { -1 } else { 0 };
    let vg = if v == g { -1 } else { 0 };
    let mut h = (vr & (g - b)) + (!vr & ((vg & (b - r + 2 * diff)) + (!vg & (r - g + 4 * diff))));
    h = (h * hdiv + (1 << (SHIFT - 1))) >> SHIFT;
    if h < 0 {
        h += 180;
    }
    (h as u8, s as u8, v as u8)
}

fn grey(b: u8, g: u8, r: u8) -> u8 {
    ((r as u32 * 4899 + g as u32 * 9617 + b as u32 * 1868 + (1 << 13)) >> 14) as u8
}

fn reflect101(i: isize, n: usize) -> usize {
    let n = n as isize;
    if n == 1 {
        return 0;
    }
    let mut i = i;
    while i < 0 || i >= n {
        i = if i < 0 { -i } else { 2 * n - 2 - i };
    }
    i as usize
}

fn bin(x: f64, lo: f64, hi: f64, n: usize) -> Option<usize> {
    if x < lo || x > hi {
        return None;
    }
    let b = ((x - lo) * n as f64 / (hi - lo)).floor() as usize;
    Some(b.min(n - 1))
}

fn finish(v: &mut [f32]) {
    let n = v.iter().map(|x| x * x).sum::<f32>().sqrt();
    if n > 1e-9 {
        v.iter_mut().for_each(|x| *x /= n);
    }
}

/// The 480-float stripes-v2 vector for one BGR person crop.
pub fn stripes_vector(bgr: &[u8], w: usize, h: usize) -> Vec<f32> {
    let img = resize_area(bgr, w, h);
    let m = (CROP_W as f64 * 0.15) as usize;
    let cols = CROP_W - 2 * m;
    let mut hs = vec![(0u8, 0u8, 0u8); cols * CROP_H];
    let mut gr = vec![0u8; cols * CROP_H];
    for y in 0..CROP_H {
        for x in 0..cols {
            let i = (y * CROP_W + x + m) * 3;
            hs[y * cols + x] = hsv(img[i], img[i + 1], img[i + 2]);
            gr[y * cols + x] = grey(img[i], img[i + 1], img[i + 2]);
        }
    }
    let px = |x: isize, y: isize| gr[reflect101(y, CROP_H) * cols + reflect101(x, cols)] as f32;
    let mut mag = vec![0f32; cols * CROP_H];
    let mut ang = vec![0f32; cols * CROP_H];
    for y in 0..CROP_H as isize {
        for x in 0..cols as isize {
            let gx = (px(x + 1, y - 1) - px(x - 1, y - 1)) + 2.0 * (px(x + 1, y) - px(x - 1, y)) + (px(x + 1, y + 1) - px(x - 1, y + 1));
            let gy = (px(x - 1, y + 1) - px(x - 1, y - 1)) + 2.0 * (px(x, y + 1) - px(x, y - 1)) + (px(x + 1, y + 1) - px(x + 1, y - 1));
            let i = y as usize * cols + x as usize;
            mag[i] = (gx * gx + gy * gy).sqrt();
            let mut a = gy.atan2(gx).to_degrees();
            if a < 0.0 {
                a += 360.0;
            }
            ang[i] = a % 180.0;
        }
    }
    let centre: Vec<f32> = (0..cols)
        .map(|c| {
            let z = (c as f64 - (cols as f64 - 1.0) / 2.0) / (cols as f64 * 0.25);
            (-0.5 * z * z).exp() as f32
        })
        .collect();

    let mut colour = vec![0f64; STRIPES * H_BINS * S_BINS];
    let mut light = vec![0f64; STRIPES * V_BINS];
    let mut texture = vec![0f64; STRIPES * G_BINS];
    let (base, extra) = (CROP_H / STRIPES, CROP_H % STRIPES);
    let mut y0 = 0;
    for s in 0..STRIPES {
        let rows = base + usize::from(s < extra);
        for y in y0..y0 + rows {
            for x in 0..cols {
                let i = y * cols + x;
                let (hh, ss, vv) = hs[i];
                let cw = centre[x];
                let wt = (ss as f32 / 255.0) * (vv as f32 / 255.0) * cw;
                if let (Some(a), Some(b)) = (bin(hh as f64, 0.0, 180.0, H_BINS), bin(ss.min(254) as f64, 0.0, 255.0, S_BINS)) {
                    colour[s * H_BINS * S_BINS + a * S_BINS + b] += wt as f64;
                }
                if let Some(b) = bin(vv as f64, 0.0, 256.0, V_BINS) {
                    light[s * V_BINS + b] += cw as f64;
                }
                if let Some(b) = bin(ang[i] as f64, 0.0, 180.0, G_BINS) {
                    texture[s * G_BINS + b] += (mag[i] * cw) as f64;
                }
            }
        }
        y0 += rows;
    }
    let mut out = Vec::with_capacity(LEN);
    for (part, weight) in [(colour, W_COLOUR), (light, W_LIGHT), (texture, W_TEXTURE)] {
        let mut v: Vec<f32> = part.iter().map(|&x| x as f32).collect();
        let sum: f32 = v.iter().sum();
        if sum > 1e-9 {
            v.iter_mut().for_each(|x| *x = (*x / sum).sqrt());
        }
        finish(&mut v);
        out.extend(v.into_iter().map(|x| x * weight));
    }
    finish(&mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hsv_matches_opencv_points() {
        // Values checked against cv2.cvtColor.
        assert_eq!(hsv(0, 0, 255), (0, 255, 255));
        assert_eq!(hsv(0, 255, 0), (60, 255, 255));
        assert_eq!(hsv(255, 0, 0), (120, 255, 255));
        assert_eq!(hsv(128, 128, 128), (0, 0, 128));
        assert_eq!(hsv(0, 0, 0), (0, 0, 0));
    }

    #[test]
    fn vector_shape_and_norm() {
        let (w, h) = (40usize, 90usize);
        let mut crop = vec![0u8; w * h * 3];
        for (i, p) in crop.chunks_exact_mut(3).enumerate() {
            let y = i / w;
            p.copy_from_slice(if y < 45 { &[200, 40, 30] } else { &[20, 30, 160] });
        }
        let v = stripes_vector(&crop, w, h);
        assert_eq!(v.len(), LEN);
        let n: f32 = v.iter().map(|x| x * x).sum::<f32>().sqrt();
        assert!((n - 1.0).abs() < 1e-4);
        let big = stripes_vector(&crop.repeat(1), w, h);
        assert_eq!(v, big);
    }
}
