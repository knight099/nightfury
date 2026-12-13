//! Audio skills: loudness, onsets, log-mel patches and an audio classifier on
//! the shared engine. Input is 16 kHz mono f32 in -1..1 (the ingest asks
//! FFmpeg for exactly that).
//!
//! - `audio_onset`: RMS level (dBFS) per window; an onset is a window louder
//!   than the median of the last ~10 s by `threshold_db` (and above a floor).
//! - `audio_classify`: YAMNet-style log-mel patches (25 ms window, 10 ms hop,
//!   64 mel bands 125..7500 Hz, `ln(mel + 0.001)`, 96 frames = 0.96 s) into a
//!   model taking `[N, 1, 96, 64]` and giving `[N, classes]` scores, with the
//!   class names from a labels file (`AUDIO_CLASSES`).

use std::collections::VecDeque;
use std::f32::consts::PI;
use std::sync::Arc;

use rustfft::{num_complex::Complex, Fft, FftPlanner};

use crate::detect::Engine;

pub const SAMPLE_RATE: usize = 16_000;
pub const WINDOW: usize = 400;
pub const HOP: usize = 160;
pub const N_FFT: usize = 512;
pub const MELS: usize = 64;
pub const PATCH_FRAMES: usize = 96;
/// Samples in one classifier patch (0.96 s).
pub const PATCH_SAMPLES: usize = (PATCH_FRAMES - 1) * HOP + WINDOW;

pub fn rms_db(x: &[f32]) -> f64 {
    if x.is_empty() {
        return -120.0;
    }
    let ms = x.iter().map(|v| (*v as f64) * (*v as f64)).sum::<f64>() / x.len() as f64;
    (10.0 * ms.max(1e-12).log10()).max(-120.0)
}

pub fn s16le_to_f32(b: &[u8]) -> Vec<f32> {
    b.chunks_exact(2).map(|c| i16::from_le_bytes([c[0], c[1]]) as f32 / 32768.0).collect()
}

pub struct Onset {
    history: VecDeque<f64>,
    keep: usize,
    pub threshold_db: f64,
    pub floor_db: f64,
}

impl Onset {
    pub fn new(keep: usize, threshold_db: f64, floor_db: f64) -> Onset {
        Onset { history: VecDeque::new(), keep: keep.max(3), threshold_db, floor_db }
    }

    /// (onset, level dBFS) for one window.
    pub fn update(&mut self, level: f64) -> bool {
        let mut sorted: Vec<f64> = self.history.iter().copied().collect();
        sorted.sort_by(f64::total_cmp);
        let median = if sorted.is_empty() { level } else { sorted[sorted.len() / 2] };
        let hit = self.history.len() >= 3 && level >= self.floor_db && level - median >= self.threshold_db;
        self.history.push_back(level);
        while self.history.len() > self.keep {
            self.history.pop_front();
        }
        hit
    }
}

fn hz_to_mel(f: f32) -> f32 {
    1127.0 * (1.0 + f / 700.0).ln()
}

/// Triangular mel filters over the rFFT bins (HTK mel, as YAMNet).
pub fn mel_filters(n_fft: usize, sr: usize, mels: usize, fmin: f32, fmax: f32) -> Vec<Vec<f32>> {
    let bins = n_fft / 2 + 1;
    let (lo, hi) = (hz_to_mel(fmin), hz_to_mel(fmax));
    let edges: Vec<f32> = (0..mels + 2).map(|i| lo + (hi - lo) * i as f32 / (mels + 1) as f32).collect();
    (0..mels)
        .map(|m| {
            (0..bins)
                .map(|b| {
                    let mel = hz_to_mel(b as f32 * sr as f32 / n_fft as f32);
                    let (l, c, r) = (edges[m], edges[m + 1], edges[m + 2]);
                    if mel <= l || mel >= r {
                        0.0
                    } else if mel <= c {
                        (mel - l) / (c - l)
                    } else {
                        (r - mel) / (r - c)
                    }
                })
                .collect()
        })
        .collect()
}

pub struct LogMel {
    fft: Arc<dyn Fft<f32>>,
    window: Vec<f32>,
    filters: Vec<Vec<f32>>,
}

impl Default for LogMel {
    fn default() -> Self {
        LogMel::new()
    }
}

impl LogMel {
    pub fn new() -> LogMel {
        let fft = FftPlanner::new().plan_fft_forward(N_FFT);
        // Periodic Hann
        let window = (0..WINDOW).map(|i| 0.5 - 0.5 * (2.0 * PI * i as f32 / WINDOW as f32).cos()).collect();
        LogMel { fft, window, filters: mel_filters(N_FFT, SAMPLE_RATE, MELS, 125.0, 7500.0) }
    }

    /// `frames x 64` log-mel, frame-major.
    pub fn compute(&self, x: &[f32]) -> Vec<f32> {
        if x.len() < WINDOW {
            return Vec::new();
        }
        let frames = (x.len() - WINDOW) / HOP + 1;
        let mut out = Vec::with_capacity(frames * MELS);
        let mut buf = vec![Complex::new(0f32, 0f32); N_FFT];
        for f in 0..frames {
            let s = &x[f * HOP..f * HOP + WINDOW];
            for (i, b) in buf.iter_mut().enumerate() {
                *b = Complex::new(if i < WINDOW { s[i] * self.window[i] } else { 0.0 }, 0.0);
            }
            self.fft.process(&mut buf);
            let mag: Vec<f32> = buf[..N_FFT / 2 + 1].iter().map(|c| c.norm()).collect();
            for filt in &self.filters {
                let e: f32 = filt.iter().zip(&mag).map(|(w, m)| w * m).sum();
                out.push((e + 0.001).ln());
            }
        }
        out
    }

    /// One classifier patch from exactly `PATCH_SAMPLES` samples.
    pub fn patch(&self, x: &[f32]) -> Option<Vec<f32>> {
        (x.len() >= PATCH_SAMPLES).then(|| self.compute(&x[x.len() - PATCH_SAMPLES..])).filter(|p| p.len() == PATCH_FRAMES * MELS)
    }
}

pub struct Classifier {
    pub engine: Engine,
    pub labels: Vec<String>,
    mel: LogMel,
}

impl Classifier {
    pub fn open(model: &str, labels: Vec<String>, provider: &str) -> Result<Classifier, String> {
        let engine = Engine::open(model, Some((PATCH_FRAMES, MELS)), 8, provider)?;
        if engine.in_c != 1 || engine.in_h != PATCH_FRAMES || engine.in_w != MELS {
            return Err(format!("audio model input must be [N,1,{PATCH_FRAMES},{MELS}], got [N,{},{},{}]", engine.in_c, engine.in_h, engine.in_w));
        }
        if labels.len() != engine.out_per_item {
            return Err(format!("{} labels for {} model outputs", labels.len(), engine.out_per_item));
        }
        Ok(Classifier { engine, labels, mel: LogMel::new() })
    }

    /// Classes scoring at least `min` on the last 0.96 s, best first.
    pub fn classify(&self, x: &[f32], min: f32) -> Result<Vec<(String, f64)>, String> {
        let Some(p) = self.mel.patch(x) else { return Ok(Vec::new()) };
        let out = self.engine.infer(p)?;
        Ok(top_scores(&out, &self.labels, min))
    }
}

/// Scores as probabilities (sigmoid when the model gave logits), filtered, best first.
pub fn top_scores(out: &[f32], labels: &[String], min: f32) -> Vec<(String, f64)> {
    let logits = out.iter().any(|v| *v < 0.0 || *v > 1.0);
    let mut v: Vec<(String, f64)> = out
        .iter()
        .zip(labels)
        .map(|(s, l)| (l.clone(), if logits { 1.0 / (1.0 + (-s).exp()) } else { *s } as f64))
        .filter(|(_, s)| *s >= min as f64)
        .collect();
    v.sort_by(|a, b| b.1.total_cmp(&a.1));
    v.truncate(10);
    v
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tone(hz: f32, secs: f32, amp: f32) -> Vec<f32> {
        (0..(secs * SAMPLE_RATE as f32) as usize).map(|i| amp * (2.0 * PI * hz * i as f32 / SAMPLE_RATE as f32).sin()).collect()
    }

    #[test]
    fn levels_and_onsets() {
        assert!((rms_db(&tone(440.0, 0.5, 1.0)) - (-3.01)).abs() < 0.1);
        assert_eq!(rms_db(&[]), -120.0);
        assert_eq!(s16le_to_f32(&[0, 0x80, 0xff, 0x7f]), vec![-1.0, 32767.0 / 32768.0]);
        let mut o = Onset::new(20, 12.0, -50.0);
        for _ in 0..5 {
            assert!(!o.update(-60.0));
        }
        assert!(!o.update(-55.0), "below the floor");
        assert!(o.update(-20.0));
        assert!(!o.update(-58.0));
    }

    #[test]
    fn log_mel_shape_and_peak_band() {
        let m = LogMel::new();
        assert_eq!(PATCH_SAMPLES, 15_600);
        let p = m.patch(&tone(1000.0, 1.0, 0.5)).unwrap();
        assert_eq!(p.len(), PATCH_FRAMES * MELS);
        let frame = &p[40 * MELS..41 * MELS];
        let peak = frame.iter().enumerate().max_by(|a, b| a.1.total_cmp(b.1)).unwrap().0;
        // 1 kHz sits in the lower third of 125..7500 Hz on the mel scale.
        assert!((12..26).contains(&peak), "peak band {peak}");
        assert!(m.patch(&tone(1000.0, 0.5, 0.5)).is_none());
        let filters = mel_filters(N_FFT, SAMPLE_RATE, MELS, 125.0, 7500.0);
        assert!(filters.iter().all(|f| f.iter().any(|w| *w > 0.0)));
    }

    #[test]
    fn scores() {
        let labels: Vec<String> = ["Speech", "Glass", "Siren"].iter().map(|s| s.to_string()).collect();
        let t = top_scores(&[0.1, 0.9, 0.5], &labels, 0.3);
        assert_eq!(t[0].0, "Glass");
        assert_eq!(t.len(), 2);
        let l = top_scores(&[-3.0, 2.0, 0.0], &labels, 0.4);
        assert_eq!(l.iter().map(|x| x.0.as_str()).collect::<Vec<_>>(), vec!["Glass", "Siren"]);
    }
}
