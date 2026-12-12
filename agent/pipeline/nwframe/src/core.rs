//! The per-frame work of one camera, without Python.
//!
//! Every decoded frame (10 a second per camera) goes through `Pipeline::push`:
//! motion check, sampling decision, clip ring. Only the frames the sampler
//! keeps are handed on to the Python side (YOLO, vision, events).
//!
//! Motion follows `motion_detector.py` (grey, 21x21 Gaussian, absdiff > 25,
//! changed share > 1%) on a 4x4-averaged image: the blur removes the detail
//! the full-size image adds, so the answer is nearly the same at 1/16 of the
//! pixels (agreement with the OpenCV version is measured by
//! `tools/frame_loop_bench.py --agreement`). Sampling follows
//! `frame_sampler.py` exactly, including the 160x90 correlation duplicate
//! check.

use std::collections::VecDeque;

/// BGR24 to grey with OpenCV's fixed-point weights (cv2.COLOR_BGR2GRAY).
#[inline]
fn grey_px(b: u8, g: u8, r: u8) -> u32 {
    (r as u32 * 4899 + g as u32 * 9617 + b as u32 * 1868 + (1 << 13)) >> 14
}

/// Grey image averaged over `f`x`f` blocks (width/height truncated to a multiple of f).
pub fn grey_downsample(bgr: &[u8], w: usize, h: usize, f: usize) -> (Vec<u8>, usize, usize) {
    let (ow, oh) = (w / f, h / f);
    let mut acc = vec![0u32; ow];
    let mut out = vec![0u8; ow * oh];
    let area = (f * f) as u32;
    for oy in 0..oh {
        acc.iter_mut().for_each(|a| *a = 0);
        for y in oy * f..oy * f + f {
            let row = &bgr[y * w * 3..(y * w + ow * f) * 3];
            for (ox, a) in acc.iter_mut().enumerate() {
                let px = &row[ox * f * 3..(ox * f + f) * 3];
                let mut s = 0u32;
                for p in px.chunks_exact(3) {
                    s += grey_px(p[0], p[1], p[2]);
                }
                *a += s;
            }
        }
        for (ox, a) in acc.iter().enumerate() {
            out[oy * ow + ox] = ((a + area / 2) / area) as u8;
        }
    }
    (out, ow, oh)
}

/// Separable Gaussian, reflect-101 border, 8-bit fixed point (OpenCV's style).
pub fn gaussian(src: &[u8], w: usize, h: usize, sigma: f64, radius: usize) -> Vec<u8> {
    let mut k: Vec<f64> = (0..=2 * radius)
        .map(|i| {
            let x = i as f64 - radius as f64;
            (-x * x / (2.0 * sigma * sigma)).exp()
        })
        .collect();
    let s: f64 = k.iter().sum();
    k.iter_mut().for_each(|v| *v /= s);
    let mut ki: Vec<u32> = k.iter().map(|v| (v * 256.0).round() as u32).collect();
    let total: u32 = ki.iter().sum();
    ki[radius] = (ki[radius] as i64 + 256 - total as i64) as u32;

    let reflect = |i: isize, n: usize| -> usize {
        let n = n as isize;
        let mut i = i;
        if n == 1 {
            return 0;
        }
        while i < 0 || i >= n {
            i = if i < 0 { -i } else { 2 * n - 2 - i };
        }
        i as usize
    };
    let r = radius as isize;
    let mut tmp = vec![0u16; w * h];
    for y in 0..h {
        let row = &src[y * w..(y + 1) * w];
        for x in 0..w {
            let mut s = 0u32;
            for (j, kv) in ki.iter().enumerate() {
                s += kv * row[reflect(x as isize + j as isize - r, w)] as u32;
            }
            tmp[y * w + x] = s as u16;
        }
    }
    let mut out = vec![0u8; w * h];
    for y in 0..h {
        for x in 0..w {
            let mut s = 0u32;
            for (j, kv) in ki.iter().enumerate() {
                s += kv * tmp[reflect(y as isize + j as isize - r, h) * w + x] as u32;
            }
            out[y * w + x] = ((s + (1 << 15)) >> 16) as u8;
        }
    }
    out
}

pub struct Motion {
    prev: Option<Vec<u8>>,
    pub threshold: f64,
    pub pixel_threshold: u8,
    factor: usize,
    sigma: f64,
    radius: usize,
}

impl Motion {
    pub fn new(threshold: f64, pixel_threshold: u8) -> Self {
        // OpenCV's sigma for ksize 21 is 3.5; on a 4x-smaller image the
        // remaining blur after block averaging is about 0.85 px.
        Motion { prev: None, threshold, pixel_threshold, factor: 4, sigma: 0.85, radius: 2 }
    }

    /// (has_motion, changed share). The first frame has no motion.
    pub fn detect(&mut self, bgr: &[u8], w: usize, h: usize) -> (bool, f64) {
        let (g, gw, gh) = grey_downsample(bgr, w, h, self.factor);
        let g = gaussian(&g, gw, gh, self.sigma, self.radius);
        let ratio = match &self.prev {
            None => 0.0,
            Some(p) => {
                let n = p.iter().zip(&g).filter(|(a, b)| a.abs_diff(**b) > self.pixel_threshold).count();
                n as f64 / g.len() as f64
            }
        };
        let first = self.prev.is_none();
        self.prev = Some(g);
        if first {
            (false, 0.0)
        } else {
            (ratio > self.threshold, ratio)
        }
    }
}

/// cv2.resize(grey, (160, 90), INTER_LINEAR) on the grey frame.
pub fn grey_small(bgr: &[u8], w: usize, h: usize, ow: usize, oh: usize) -> Vec<f32> {
    let sx = w as f64 / ow as f64;
    let sy = h as f64 / oh as f64;
    let g = |x: usize, y: usize| -> f64 {
        let i = (y * w + x) * 3;
        grey_px(bgr[i], bgr[i + 1], bgr[i + 2]) as f64
    };
    let mut out = Vec::with_capacity(ow * oh);
    for oy in 0..oh {
        let fy = ((oy as f64 + 0.5) * sy - 0.5).max(0.0);
        let y0 = (fy.floor() as usize).min(h - 1);
        let y1 = (y0 + 1).min(h - 1);
        let ty = fy - y0 as f64;
        for ox in 0..ow {
            let fx = ((ox as f64 + 0.5) * sx - 0.5).max(0.0);
            let x0 = (fx.floor() as usize).min(w - 1);
            let x1 = (x0 + 1).min(w - 1);
            let tx = fx - x0 as f64;
            let v = (1.0 - ty) * ((1.0 - tx) * g(x0, y0) + tx * g(x1, y0)) + ty * ((1.0 - tx) * g(x0, y1) + tx * g(x1, y1));
            out.push(v.round() as f32);
        }
    }
    out
}

/// TM_CCOEFF_NORMED of two equal-size images: Pearson correlation; 0 when flat.
pub fn correlation(a: &[f32], b: &[f32]) -> f64 {
    let n = a.len() as f64;
    let ma = a.iter().map(|v| *v as f64).sum::<f64>() / n;
    let mb = b.iter().map(|v| *v as f64).sum::<f64>() / n;
    let (mut num, mut da, mut db) = (0.0, 0.0, 0.0);
    for (x, y) in a.iter().zip(b) {
        let (x, y) = (*x as f64 - ma, *y as f64 - mb);
        num += x * y;
        da += x * x;
        db += y * y;
    }
    let den = (da * db).sqrt();
    if den < 1e-9 {
        0.0
    } else {
        num / den
    }
}

pub struct Sampler {
    pub idle_fps: f64,
    pub active_fps: f64,
    pub no_motion_timeout: f64,
    pub load_factor: f64,
    pub active: bool,
    last_sample: f64,
    last_motion: f64,
    last_small: Option<Vec<f32>>,
    pub duplicates: u64,
}

impl Sampler {
    pub fn new(idle_fps: f64, active_fps: f64, no_motion_timeout: f64) -> Self {
        Sampler {
            idle_fps, active_fps, no_motion_timeout, load_factor: 1.0, active: false,
            last_sample: 0.0, last_motion: 0.0, last_small: None, duplicates: 0,
        }
    }

    pub fn should_sample(&mut self, bgr: &[u8], w: usize, h: usize, has_motion: bool, now: f64) -> bool {
        if has_motion {
            self.last_motion = now;
            self.active = true;
        } else if now - self.last_motion > self.no_motion_timeout {
            self.active = false;
        }
        let base = if self.active { self.active_fps } else { self.idle_fps };
        let fps = (base * self.load_factor).max(0.05);
        if now - self.last_sample < 1.0 / fps {
            return false;
        }
        let small = grey_small(bgr, w, h, 160, 90);
        if let Some(prev) = &self.last_small {
            if correlation(&small, prev) > 0.98 {
                self.duplicates += 1;
                return false;
            }
        }
        self.last_small = Some(small);
        self.last_sample = now;
        true
    }
}

/// BGR24 to planar YUV 4:2:0 (BT.601 limited range, FFmpeg's default for
/// bgr24 -> yuv420p): half the size of BGR, and what libx264 encodes.
pub fn bgr_to_yuv420p(bgr: &[u8], w: usize, h: usize) -> Vec<u8> {
    let (cw, ch) = (w / 2, h / 2);
    let mut out = vec![0u8; w * h + 2 * cw * ch];
    let (ys, rest) = out.split_at_mut(w * h);
    let (us, vs) = rest.split_at_mut(cw * ch);
    for y in 0..h {
        let row = &bgr[y * w * 3..(y + 1) * w * 3];
        let yrow = &mut ys[y * w..(y + 1) * w];
        for (x, p) in row.chunks_exact(3).enumerate() {
            let (b, g, r) = (p[0] as i32, p[1] as i32, p[2] as i32);
            yrow[x] = (((66 * r + 129 * g + 25 * b + 128) >> 8) + 16) as u8;
        }
    }
    for cy in 0..ch {
        for cx in 0..cw {
            let (mut r, mut g, mut b) = (0i32, 0i32, 0i32);
            for (dy, dx) in [(0, 0), (0, 1), (1, 0), (1, 1)] {
                let i = ((cy * 2 + dy) * w + cx * 2 + dx) * 3;
                b += bgr[i] as i32;
                g += bgr[i + 1] as i32;
                r += bgr[i + 2] as i32;
            }
            let (r, g, b) = ((r + 2) / 4, (g + 2) / 4, (b + 2) / 4);
            us[cy * cw + cx] = (((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128) as u8;
            vs[cy * cw + cx] = (((112 * r - 94 * g - 18 * b + 128) >> 8) + 128) as u8;
        }
    }
    out
}

/// Recent frames for clip cutting: YUV 4:2:0 (half of raw, ~1 ms a frame)
/// or JPEG (~1/15 of raw, ~8 ms a frame on x86).
pub struct ClipRing {
    frames: VecDeque<(f64, Vec<u8>)>,
    max_frames: usize,
    pub quality: u8,
    pub bytes: usize,
}

impl ClipRing {
    pub fn new(max_frames: usize, quality: u8) -> Self {
        ClipRing { frames: VecDeque::with_capacity(max_frames), max_frames, quality, bytes: 0 }
    }

    pub fn encode(bgr: &[u8], w: usize, h: usize, quality: u8) -> Vec<u8> {
        let mut out = Vec::with_capacity(w * h / 8);
        let enc = jpeg_encoder::Encoder::new(&mut out, quality);
        let _ = enc.encode(bgr, w as u16, h as u16, jpeg_encoder::ColorType::Bgr);
        out
    }

    pub fn push(&mut self, ts: f64, jpeg: Vec<u8>) {
        if self.max_frames == 0 {
            return;
        }
        if self.frames.len() == self.max_frames {
            if let Some((_, old)) = self.frames.pop_front() {
                self.bytes -= old.len();
            }
        }
        self.bytes += jpeg.len();
        self.frames.push_back((ts, jpeg));
    }

    pub fn window(&self, since: f64) -> Vec<Vec<u8>> {
        self.frames.iter().filter(|(t, _)| *t >= since).map(|(_, f)| f.clone()).collect()
    }

    pub fn len(&self) -> usize {
        self.frames.len()
    }

    pub fn is_empty(&self) -> bool {
        self.frames.is_empty()
    }

    pub fn duration(&self) -> f64 {
        match (self.frames.front(), self.frames.back()) {
            (Some(a), Some(b)) if self.frames.len() >= 2 => b.0 - a.0,
            _ => 0.0,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(w: usize, h: usize, f: impl Fn(usize, usize) -> [u8; 3]) -> Vec<u8> {
        let mut v = Vec::with_capacity(w * h * 3);
        for y in 0..h {
            for x in 0..w {
                v.extend_from_slice(&f(x, y));
            }
        }
        v
    }

    #[test]
    fn grey_matches_opencv_weights() {
        assert_eq!(grey_px(0, 0, 255), 76);
        assert_eq!(grey_px(0, 255, 0), 150);
        assert_eq!(grey_px(255, 0, 0), 29);
        assert_eq!(grey_px(255, 255, 255), 255);
    }

    #[test]
    fn blur_keeps_flat_images_flat() {
        let src = vec![77u8; 40 * 30];
        assert!(gaussian(&src, 40, 30, 0.85, 2).iter().all(|v| *v == 77));
    }

    #[test]
    fn motion_sees_a_moving_box_and_not_a_still_scene() {
        let (w, h) = (320, 180);
        let still = frame(w, h, |_, _| [60, 60, 60]);
        let moved = frame(w, h, |x, y| if (100..160).contains(&x) && (40..140).contains(&y) { [220, 220, 220] } else { [60, 60, 60] });
        let mut m = Motion::new(0.01, 25);
        assert_eq!(m.detect(&still, w, h), (false, 0.0));
        assert!(!m.detect(&still, w, h).0);
        let (hit, ratio) = m.detect(&moved, w, h);
        assert!(hit && ratio > 0.08 && ratio < 0.14, "{ratio}");
    }

    #[test]
    fn sampler_rate_limits_and_drops_duplicates() {
        let (w, h) = (320, 180);
        let a = frame(w, h, |x, y| [(x % 256) as u8, (y % 256) as u8, 30]);
        let b = frame(w, h, |x, y| [(y % 256) as u8, (x % 256) as u8, 200]);
        let mut s = Sampler::new(1.0, 5.0, 10.0);
        assert!(s.should_sample(&a, w, h, false, 100.0));
        assert!(!s.should_sample(&b, w, h, false, 100.5)); // idle: 1 fps
        assert!(!s.should_sample(&a, w, h, false, 101.2)); // same picture
        assert_eq!(s.duplicates, 1);
        assert!(s.should_sample(&b, w, h, true, 101.3)); // motion: active 5 fps
        assert!(!s.should_sample(&a, w, h, true, 101.4));
        assert!(s.should_sample(&a, w, h, true, 101.55));
        s.load_factor = 0.1; // over capacity: 0.5 fps
        assert!(!s.should_sample(&b, w, h, true, 102.0));
    }

    #[test]
    fn correlation_is_pearson() {
        let a: Vec<f32> = (0..100).map(|v| v as f32).collect();
        let b: Vec<f32> = (0..100).map(|v| (v * 2 + 5) as f32).collect();
        assert!((correlation(&a, &b) - 1.0).abs() < 1e-9);
        assert_eq!(correlation(&vec![3.0; 10], &vec![3.0; 10]), 0.0);
    }

    #[test]
    fn ring_keeps_the_newest_frames() {
        let mut r = ClipRing::new(3, 80);
        for i in 0..5 {
            r.push(i as f64, vec![i as u8; 10 + i]);
        }
        assert_eq!(r.len(), 3);
        assert_eq!(r.bytes, 12 + 13 + 14);
        assert_eq!(r.window(3.0).len(), 2);
        assert_eq!(r.duration(), 2.0);
        let jpeg = ClipRing::encode(&frame(64, 48, |x, _| [x as u8, 0, 0]), 64, 48, 80);
        assert_eq!(&jpeg[..2], &[0xFF, 0xD8]);
        let yuv = bgr_to_yuv420p(&frame(4, 2, |_, _| [255, 255, 255]), 4, 2);
        assert_eq!(yuv, vec![235, 235, 235, 235, 235, 235, 235, 235, 128, 128, 128, 128]);
    }
}

#[cfg(test)]
mod bench {
    use super::*;
    use std::time::Instant;

    #[test]
    #[ignore]
    fn per_frame_costs() {
        let (w, h) = (1280, 720);
        let f: Vec<u8> = match std::env::var("NWFRAME_BENCH_FRAME") {
            Ok(p) => std::fs::read(p).unwrap(),
            Err(_) => (0..w * h * 3).map(|i| ((i * 7919) % 251) as u8).collect(),
        };
        let n = 50;
        let t = Instant::now();
        let mut m = Motion::new(0.01, 25);
        for _ in 0..n { m.detect(&f, w, h); }
        let motion = t.elapsed().as_secs_f64() / n as f64 * 1e3;
        let t = Instant::now();
        for _ in 0..n { grey_small(&f, w, h, 160, 90); }
        let small = t.elapsed().as_secs_f64() / n as f64 * 1e3;
        let t = Instant::now();
        let mut bytes = 0;
        for _ in 0..n { bytes = ClipRing::encode(&f, w, h, 85).len(); }
        let jpeg = t.elapsed().as_secs_f64() / n as f64 * 1e3;
        let t = Instant::now();
        for _ in 0..n { let v = f.clone(); std::hint::black_box(v); }
        let copy = t.elapsed().as_secs_f64() / n as f64 * 1e3;
        let t = Instant::now();
        for _ in 0..n { std::hint::black_box(bgr_to_yuv420p(&f, w, h)); }
        let yuv = t.elapsed().as_secs_f64() / n as f64 * 1e3;
        println!("ms/frame motion {motion:.2} dedup-resize {small:.2} jpeg85 {jpeg:.2} ({bytes} B) yuv420p {yuv:.2} copy {copy:.2}");
    }
}
