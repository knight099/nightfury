//! `nwframe`: one camera's per-frame loop on its own thread, outside Python.
//!
//! `FrameLoop` reads raw BGR24 frames from FFmpeg's stdout (a file
//! descriptor), runs the motion gate, the sampler and the clip ring on every
//! frame, and queues only the sampled frames for Python. Python's lock is
//! never taken per frame; it is released while Python waits for a sample.

pub mod core;
pub mod detect;
pub mod encode;
pub mod reid;
pub mod track;
#[cfg(feature = "python")]
mod py_ai;

#[cfg(feature = "python")]
mod py {
    use std::collections::VecDeque;
    use std::fs::File;
    use std::io::Read;
    #[cfg(unix)]
    use std::os::fd::{BorrowedFd, RawFd};
    #[cfg(windows)]
    use std::os::windows::io::{BorrowedHandle, RawHandle};
    /// FFmpeg's stdout: a file descriptor on Unix, a HANDLE (as an integer,
    /// from `msvcrt.get_osfhandle`) on Windows.
    #[cfg(unix)]
    type Source = RawFd;
    #[cfg(windows)]
    type Source = isize;

    #[cfg(unix)]
    fn open_source(fd: Source) -> std::io::Result<File> {
        Ok(File::from(unsafe { BorrowedFd::borrow_raw(fd) }.try_clone_to_owned()?))
    }
    #[cfg(windows)]
    fn open_source(h: Source) -> std::io::Result<File> {
        Ok(File::from(unsafe { BorrowedHandle::borrow_raw(h as RawHandle) }.try_clone_to_owned()?))
    }
    use std::sync::{Arc, Condvar, Mutex};
    use std::thread;
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

    use numpy::ndarray::Array3;
    use numpy::IntoPyArray;
    use pyo3::prelude::*;
    use pyo3::types::{PyBytes, PyDict};

    use crate::core::{bgr_to_yuv420p, ClipRing, Motion, Sampler};

    const QUEUE: usize = 2;

    struct Sample {
        frame: Vec<u8>,
        motion: bool,
        ratio: f64,
        ts: f64,
    }

    #[derive(Default)]
    struct Stats {
        frames: u64,
        motion_frames: u64,
        sampled: u64,
        samples_dropped: u64,
        busy_ns: u128,
    }

    struct State {
        samples: VecDeque<Sample>,
        latest: Option<Arc<Vec<u8>>>,
        latest_seq: u64,
        ring: ClipRing,
        stats: Stats,
        duplicates: u64,
        active: bool,
        load_factor: f64,
        eof: bool,
        stop: bool,
    }

    struct Shared {
        state: Mutex<State>,
        cv: Condvar,
    }

    fn now() -> f64 {
        SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
    }

    #[derive(Clone, Copy, PartialEq)]
    enum ClipFormat {
        Yuv420p,
        Jpeg,
    }

    #[pyclass]
    struct FrameLoop {
        shared: Arc<Shared>,
        width: usize,
        height: usize,
        clip_format: ClipFormat,
    }

    #[allow(clippy::too_many_arguments)]
    fn run(
        shared: Arc<Shared>, mut src: File, w: usize, h: usize, mut motion: Motion, mut sampler: Sampler,
        quality: u8, ring_on: bool, clip: ClipFormat,
    ) {
        let size = w * h * 3;
        loop {
            let mut buf = vec![0u8; size];
            if src.read_exact(&mut buf).is_err() {
                break;
            }
            let started = Instant::now();
            let ts = now();
            let lf = {
                let st = shared.state.lock().unwrap();
                if st.stop {
                    break;
                }
                st.load_factor
            };
            sampler.load_factor = lf;
            let (has_motion, ratio) = motion.detect(&buf, w, h);
            let keep = sampler.should_sample(&buf, w, h, has_motion, ts);
            let stored = match (ring_on, clip) {
                (false, _) => None,
                (true, ClipFormat::Yuv420p) => Some(bgr_to_yuv420p(&buf, w, h)),
                (true, ClipFormat::Jpeg) => Some(ClipRing::encode(&buf, w, h, quality)),
            };
            let busy = started.elapsed().as_nanos();

            let frame = Arc::new(buf);
            let mut st = shared.state.lock().unwrap();
            st.stats.frames += 1;
            st.stats.motion_frames += has_motion as u64;
            st.stats.busy_ns += busy;
            st.duplicates = sampler.duplicates;
            st.active = sampler.active;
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
        let mut st = shared.state.lock().unwrap();
        st.eof = true;
        drop(st);
        shared.cv.notify_all();
    }

    #[pymethods]
    impl FrameLoop {
        /// Start reading frames from ``fd`` (FFmpeg's stdout) on a new thread.
        #[new]
        #[pyo3(signature = (fd, width, height, ring_frames=50, jpeg_quality=85, motion_threshold=0.01,
                            pixel_threshold=25, idle_fps=1.0, active_fps=5.0, no_motion_timeout=10.0,
                            clip_format="yuv420p"))]
        #[allow(clippy::too_many_arguments)]
        fn new(
            fd: Source, width: usize, height: usize, ring_frames: usize, jpeg_quality: u8, motion_threshold: f64,
            pixel_threshold: u8, idle_fps: f64, active_fps: f64, no_motion_timeout: f64, clip_format: &str,
        ) -> PyResult<Self> {
            let clip = match clip_format {
                "yuv420p" => ClipFormat::Yuv420p,
                "jpeg" => ClipFormat::Jpeg,
                other => return Err(pyo3::exceptions::PyValueError::new_err(format!("clip_format {other}: yuv420p or jpeg"))),
            };
            // Our own copy of the descriptor: Python may close its file object.
            let src = open_source(fd)?;
            let shared = Arc::new(Shared {
                state: Mutex::new(State {
                    samples: VecDeque::with_capacity(QUEUE),
                    latest: None,
                    latest_seq: 0,
                    ring: ClipRing::new(ring_frames, jpeg_quality),
                    stats: Stats::default(),
                    duplicates: 0,
                    active: false,
                    load_factor: 1.0,
                    eof: false,
                    stop: false,
                }),
                cv: Condvar::new(),
            });
            let s2 = shared.clone();
            let motion = Motion::new(motion_threshold, pixel_threshold);
            let sampler = Sampler::new(idle_fps, active_fps, no_motion_timeout);
            thread::Builder::new()
                .name("nwframe".into())
                .spawn(move || run(s2, src, width, height, motion, sampler, jpeg_quality, ring_frames > 0, clip))?;
            Ok(FrameLoop { shared, width, height, clip_format: clip })
        }

        /// The next sampled frame as ``(frame, has_motion, motion_ratio, ts)``,
        /// or None after ``timeout`` seconds or at end of stream (see ``eof``).
        /// Python's lock is released while waiting.
        fn next_sample<'py>(&self, py: Python<'py>, timeout: f64) -> PyResult<Option<(Bound<'py, PyAny>, bool, f64, f64)>> {
            let shared = self.shared.clone();
            let got = py.detach(move || {
                let deadline = Instant::now() + Duration::from_secs_f64(timeout.max(0.0));
                let mut st = shared.state.lock().unwrap();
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
                    st = shared.cv.wait_timeout(st, left).unwrap().0;
                }
            });
            match got {
                None => Ok(None),
                Some(s) => {
                    let arr = Array3::from_shape_vec((self.height, self.width, 3), s.frame)
                        .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
                    Ok(Some((arr.into_pyarray(py).into_any(), s.motion, s.ratio, s.ts)))
                }
            }
        }

        /// True once FFmpeg's stream has ended and every sample was taken.
        #[getter]
        fn eof(&self) -> bool {
            let st = self.shared.state.lock().unwrap();
            st.eof && st.samples.is_empty()
        }

        /// ``(seq, frame)`` of the newest frame, or None; ``seq`` changes with each frame.
        fn latest<'py>(&self, py: Python<'py>) -> PyResult<Option<(u64, Bound<'py, PyAny>)>> {
            let (seq, f) = {
                let st = self.shared.state.lock().unwrap();
                match &st.latest {
                    None => return Ok(None),
                    Some(f) => (st.latest_seq, f.clone()),
                }
            };
            let arr = Array3::from_shape_vec((self.height, self.width, 3), f.as_ref().clone())
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
            Ok(Some((seq, arr.into_pyarray(py).into_any())))
        }

        /// "yuv420p" or "jpeg": how ``window`` frames are stored.
        #[getter]
        fn clip_format(&self) -> &'static str {
            if self.clip_format == ClipFormat::Jpeg { "jpeg" } else { "yuv420p" }
        }

        /// Stored frames from the last ``seconds_before`` seconds, oldest first.
        fn window<'py>(&self, py: Python<'py>, seconds_before: f64) -> Vec<Bound<'py, PyBytes>> {
            let frames = self.shared.state.lock().unwrap().ring.window(now() - seconds_before);
            frames.iter().map(|f| PyBytes::new(py, f)).collect()
        }

        #[getter]
        fn buffer_duration(&self) -> f64 {
            self.shared.state.lock().unwrap().ring.duration()
        }

        fn set_load_factor(&self, factor: f64) {
            self.shared.state.lock().unwrap().load_factor = factor.clamp(0.01, 1.0);
        }

        fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
            let st = self.shared.state.lock().unwrap();
            let d = PyDict::new(py);
            d.set_item("frames", st.stats.frames)?;
            d.set_item("motion_frames", st.stats.motion_frames)?;
            d.set_item("sampled", st.stats.sampled)?;
            d.set_item("samples_dropped", st.stats.samples_dropped)?;
            d.set_item("duplicates", st.duplicates)?;
            d.set_item("active", st.active)?;
            d.set_item("busy_seconds", st.stats.busy_ns as f64 / 1e9)?;
            d.set_item("ring_frames", st.ring.len())?;
            d.set_item("ring_bytes", st.ring.bytes)?;
            Ok(d)
        }

        /// Stop after the frame being read (the thread ends when FFmpeg's pipe closes).
        fn close(&self) {
            self.shared.state.lock().unwrap().stop = true;
            self.shared.cv.notify_all();
        }
    }

    /// The motion gate alone, for comparing with motion_detector.py.
    #[pyclass(name = "MotionDetector")]
    struct PyMotion(Motion);

    #[pymethods]
    impl PyMotion {
        #[new]
        #[pyo3(signature = (threshold=0.01, pixel_threshold=25))]
        fn new(threshold: f64, pixel_threshold: u8) -> Self {
            PyMotion(Motion::new(threshold, pixel_threshold))
        }

        /// ``(has_motion, motion_ratio)`` for one HxWx3 uint8 BGR frame.
        fn detect(&mut self, py: Python<'_>, frame: numpy::PyReadonlyArray3<'_, u8>) -> PyResult<(bool, f64)> {
            let view = frame.as_array();
            let shape = view.shape().to_vec();
            if shape[2] != 3 {
                return Err(pyo3::exceptions::PyValueError::new_err("expected HxWx3 BGR"));
            }
            let data: Vec<u8> = match view.as_slice() { Some(s) => s.to_vec(), None => view.iter().copied().collect() };
            let m = &mut self.0;
            Ok(py.detach(|| m.detect(&data, shape[1], shape[0])))
        }
    }

    #[pymodule]
    fn nwframe(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<FrameLoop>()?;
        m.add_class::<PyMotion>()?;
        crate::py_ai::register(m)?;
        Ok(())
    }
}
