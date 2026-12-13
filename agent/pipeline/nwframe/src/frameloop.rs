//! One camera's per-frame loop on its own thread, without Python.
//!
//! Reads raw BGR24 frames from FFmpeg's stdout, runs the motion gate, the
//! sampler and the clip ring on every frame, and queues only the sampled
//! frames. Used by the Python module (`nwframe.FrameLoop`) and by `nwpipe`.

use std::collections::VecDeque;
use std::io::Read;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::core::{bgr_to_yuv420p, ClipRing, Motion, Sampler};

pub const QUEUE: usize = 2;

pub struct Sample {
    pub frame: Vec<u8>,
    pub motion: bool,
    pub ratio: f64,
    pub ts: f64,
}

#[derive(Default, Clone)]
pub struct Stats {
    pub frames: u64,
    pub motion_frames: u64,
    pub sampled: u64,
    pub samples_dropped: u64,
    pub duplicates: u64,
    pub active: bool,
    pub busy_ns: u128,
    pub ring_frames: usize,
    pub ring_bytes: usize,
}

struct State {
    samples: VecDeque<Sample>,
    latest: Option<Arc<Vec<u8>>>,
    latest_seq: u64,
    ring: ClipRing,
    stats: Stats,
    load_factor: f64,
    rates: Option<(f64, f64)>,
    eof: bool,
    stop: bool,
}

struct Shared {
    state: Mutex<State>,
    cv: Condvar,
}

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum ClipFormat {
    Yuv420p,
    Jpeg,
}

impl ClipFormat {
    pub fn parse(s: &str) -> Result<ClipFormat, String> {
        match s {
            "yuv420p" => Ok(ClipFormat::Yuv420p),
            "jpeg" => Ok(ClipFormat::Jpeg),
            other => Err(format!("clip_format {other}: yuv420p or jpeg")),
        }
    }
    pub fn name(&self) -> &'static str {
        match self {
            ClipFormat::Yuv420p => "yuv420p",
            ClipFormat::Jpeg => "jpeg",
        }
    }
}

#[derive(Clone, Debug)]
pub struct LoopConfig {
    pub width: usize,
    pub height: usize,
    pub ring_frames: usize,
    pub jpeg_quality: u8,
    pub motion_threshold: f64,
    pub pixel_threshold: u8,
    pub idle_fps: f64,
    pub active_fps: f64,
    pub no_motion_timeout: f64,
    pub clip_format: ClipFormat,
}

impl LoopConfig {
    pub fn new(width: usize, height: usize) -> LoopConfig {
        LoopConfig {
            width,
            height,
            ring_frames: 50,
            jpeg_quality: 85,
            motion_threshold: 0.01,
            pixel_threshold: 25,
            idle_fps: 1.0,
            active_fps: 5.0,
            no_motion_timeout: 10.0,
            clip_format: ClipFormat::Yuv420p,
        }
    }
}

/// Handle to the reading thread. Cloning shares the same loop.
#[derive(Clone)]
pub struct FrameLoop {
    shared: Arc<Shared>,
    pub width: usize,
    pub height: usize,
    pub clip_format: ClipFormat,
}

fn run<R: Read>(shared: Arc<Shared>, mut src: R, cfg: LoopConfig) {
    let (w, h) = (cfg.width, cfg.height);
    let size = w * h * 3;
    let mut motion = Motion::new(cfg.motion_threshold, cfg.pixel_threshold);
    let mut sampler = Sampler::new(cfg.idle_fps, cfg.active_fps, cfg.no_motion_timeout);
    let ring_on = cfg.ring_frames > 0;
    loop {
        let mut buf = vec![0u8; size];
        if src.read_exact(&mut buf).is_err() {
            break;
        }
        let started = Instant::now();
        let ts = now();
        let (lf, rates) = {
            let st = shared.state.lock().unwrap();
            if st.stop {
                break;
            }
            (st.load_factor, st.rates)
        };
        sampler.load_factor = lf;
        if let Some((idle, active)) = rates {
            sampler.idle_fps = idle;
            sampler.active_fps = active;
        }
        let (has_motion, ratio) = motion.detect(&buf, w, h);
        let keep = sampler.should_sample(&buf, w, h, has_motion, ts);
        let stored = match (ring_on, cfg.clip_format) {
            (false, _) => None,
            (true, ClipFormat::Yuv420p) => Some(bgr_to_yuv420p(&buf, w, h)),
            (true, ClipFormat::Jpeg) => Some(ClipRing::encode(&buf, w, h, cfg.jpeg_quality)),
        };
        let busy = started.elapsed().as_nanos();

        let frame = Arc::new(buf);
        let mut st = shared.state.lock().unwrap();
        st.stats.frames += 1;
        st.stats.motion_frames += has_motion as u64;
        st.stats.busy_ns += busy;
        st.stats.duplicates = sampler.duplicates;
        st.stats.active = sampler.active;
        if let Some(f) = stored {
            st.ring.push(ts, f);
        }
        if keep {
            st.stats.sampled += 1;
            if st.samples.len() == QUEUE {
                st.samples.pop_front();
                st.stats.samples_dropped += 1;
            }
            st.samples.push_back(Sample { frame: frame.as_ref().clone(), motion: has_motion, ratio, ts });
        }
        st.latest = Some(frame);
        st.latest_seq += 1;
        drop(st);
        if keep {
            shared.cv.notify_all();
        }
    }
    shared.state.lock().unwrap().eof = true;
    shared.cv.notify_all();
}

impl FrameLoop {
    /// Start reading frames from `src` on a new thread.
    pub fn start<R: Read + Send + 'static>(src: R, cfg: LoopConfig) -> std::io::Result<FrameLoop> {
        let shared = Arc::new(Shared {
            state: Mutex::new(State {
                samples: VecDeque::with_capacity(QUEUE),
                latest: None,
                latest_seq: 0,
                ring: ClipRing::new(cfg.ring_frames, cfg.jpeg_quality),
                stats: Stats::default(),
                load_factor: 1.0,
                rates: None,
                eof: false,
                stop: false,
            }),
            cv: Condvar::new(),
        });
        let s2 = shared.clone();
        let (width, height, clip_format) = (cfg.width, cfg.height, cfg.clip_format);
        thread::Builder::new().name("nwframe".into()).spawn(move || run(s2, src, cfg))?;
        Ok(FrameLoop { shared, width, height, clip_format })
    }

    /// The next sampled frame, or None after `timeout` seconds or at end of stream.
    pub fn next_sample(&self, timeout: f64) -> Option<Sample> {
        let deadline = Instant::now() + Duration::from_secs_f64(timeout.max(0.0));
        let mut st = self.shared.state.lock().unwrap();
        loop {
            if let Some(s) = st.samples.pop_front() {
                return Some(s);
            }
            if st.eof || st.stop {
                return None;
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return None;
            }
            st = self.shared.cv.wait_timeout(st, left).unwrap().0;
        }
    }

    /// True once the stream has ended and every sample was taken.
    pub fn eof(&self) -> bool {
        let st = self.shared.state.lock().unwrap();
        st.eof && st.samples.is_empty()
    }

    /// `(seq, frame)` of the newest frame; `seq` changes with each frame.
    pub fn latest(&self) -> Option<(u64, Arc<Vec<u8>>)> {
        let st = self.shared.state.lock().unwrap();
        st.latest.as_ref().map(|f| (st.latest_seq, f.clone()))
    }

    /// Stored frames from the last `seconds_before` seconds, oldest first.
    pub fn window(&self, seconds_before: f64) -> Vec<Vec<u8>> {
        self.shared.state.lock().unwrap().ring.window(now() - seconds_before)
    }

    pub fn buffer_duration(&self) -> f64 {
        self.shared.state.lock().unwrap().ring.duration()
    }

    pub fn set_load_factor(&self, factor: f64) {
        self.shared.state.lock().unwrap().load_factor = factor.clamp(0.01, 1.0);
    }

    /// Change the sampling rates (idle, active fps) while running: the
    /// demand scheduler raises them when a task agent needs more samples.
    pub fn set_rates(&self, idle_fps: f64, active_fps: f64) {
        let idle = idle_fps.clamp(0.05, 30.0);
        self.shared.state.lock().unwrap().rates = Some((idle, active_fps.clamp(idle, 30.0)));
    }

    pub fn stats(&self) -> Stats {
        let st = self.shared.state.lock().unwrap();
        let mut s = st.stats.clone();
        s.ring_frames = st.ring.len();
        s.ring_bytes = st.ring.bytes;
        s
    }

    /// Stop after the frame being read (the thread ends when the pipe closes).
    pub fn close(&self) {
        self.shared.state.lock().unwrap().stop = true;
        self.shared.cv.notify_all();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn samples_from_a_reader() {
        let (w, h) = (64, 48);
        let mut data = Vec::new();
        for i in 0..30u8 {
            data.extend(std::iter::repeat(i.wrapping_mul(8)).take(w * h * 3));
        }
        let mut cfg = LoopConfig::new(w, h);
        cfg.ring_frames = 10;
        let fl = FrameLoop::start(std::io::Cursor::new(data), cfg).unwrap();
        let first = fl.next_sample(2.0).expect("a sample");
        assert_eq!(first.frame.len(), w * h * 3);
        while fl.next_sample(0.5).is_some() {}
        assert!(fl.eof());
        let st = fl.stats();
        assert_eq!(st.frames, 30);
        assert_eq!(st.ring_frames, 10);
        assert!(fl.latest().is_some());
    }
}
