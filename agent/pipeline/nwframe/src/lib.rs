//! `nwframe`: one camera's per-frame loop on its own thread, outside Python.
//!
//! `FrameLoop` (see `frameloop`) reads raw BGR24 frames from FFmpeg's stdout (a file
//! descriptor), runs the motion gate, the sampler and the clip ring on every
//! frame, and queues only the sampled frames for Python. Python's lock is
//! never taken per frame; it is released while Python waits for a sample.

pub mod audio;
pub mod core;
pub mod detect;
pub mod encode;
pub mod frameloop;
pub mod reid;
pub mod skills;
pub mod track;
#[cfg(feature = "python")]
mod py_ai;

#[cfg(feature = "python")]
mod py {
    use std::fs::File;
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

    use numpy::ndarray::Array3;
    use numpy::IntoPyArray;
    use pyo3::prelude::*;
    use pyo3::types::{PyBytes, PyDict};

    use crate::core::Motion;
    use crate::frameloop::{self, ClipFormat, LoopConfig};

    #[pyclass]
    struct FrameLoop(frameloop::FrameLoop);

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
            let clip = ClipFormat::parse(clip_format).map_err(pyo3::exceptions::PyValueError::new_err)?;
            // Our own copy of the descriptor: Python may close its file object.
            let src = open_source(fd)?;
            let cfg = LoopConfig {
                width, height, ring_frames, jpeg_quality, motion_threshold, pixel_threshold,
                idle_fps, active_fps, no_motion_timeout, clip_format: clip,
            };
            Ok(FrameLoop(frameloop::FrameLoop::start(src, cfg)?))
        }

        /// The next sampled frame as ``(frame, has_motion, motion_ratio, ts)``,
        /// or None after ``timeout`` seconds or at end of stream (see ``eof``).
        /// Python's lock is released while waiting.
        fn next_sample<'py>(&self, py: Python<'py>, timeout: f64) -> PyResult<Option<(Bound<'py, PyAny>, bool, f64, f64)>> {
            let fl = self.0.clone();
            match py.detach(move || fl.next_sample(timeout)) {
                None => Ok(None),
                Some(s) => {
                    let arr = Array3::from_shape_vec((self.0.height, self.0.width, 3), s.frame)
                        .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
                    Ok(Some((arr.into_pyarray(py).into_any(), s.motion, s.ratio, s.ts)))
                }
            }
        }

        /// True once FFmpeg's stream has ended and every sample was taken.
        #[getter]
        fn eof(&self) -> bool {
            self.0.eof()
        }

        /// ``(seq, frame)`` of the newest frame, or None; ``seq`` changes with each frame.
        fn latest<'py>(&self, py: Python<'py>) -> PyResult<Option<(u64, Bound<'py, PyAny>)>> {
            let Some((seq, f)) = self.0.latest() else { return Ok(None) };
            let arr = Array3::from_shape_vec((self.0.height, self.0.width, 3), f.as_ref().clone())
                .map_err(|e| pyo3::exceptions::PyValueError::new_err(e.to_string()))?;
            Ok(Some((seq, arr.into_pyarray(py).into_any())))
        }

        /// "yuv420p" or "jpeg": how ``window`` frames are stored.
        #[getter]
        fn clip_format(&self) -> &'static str {
            self.0.clip_format.name()
        }

        /// Stored frames from the last ``seconds_before`` seconds, oldest first.
        fn window<'py>(&self, py: Python<'py>, seconds_before: f64) -> Vec<Bound<'py, PyBytes>> {
            self.0.window(seconds_before).iter().map(|f| PyBytes::new(py, f)).collect()
        }

        #[getter]
        fn buffer_duration(&self) -> f64 {
            self.0.buffer_duration()
        }

        fn set_load_factor(&self, factor: f64) {
            self.0.set_load_factor(factor)
        }

        /// Sampling rates (idle, active fps) while running.
        fn set_rates(&self, idle_fps: f64, active_fps: f64) {
            self.0.set_rates(idle_fps, active_fps)
        }

        fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
            let st = self.0.stats();
            let d = PyDict::new(py);
            d.set_item("frames", st.frames)?;
            d.set_item("motion_frames", st.motion_frames)?;
            d.set_item("sampled", st.sampled)?;
            d.set_item("samples_dropped", st.samples_dropped)?;
            d.set_item("duplicates", st.duplicates)?;
            d.set_item("active", st.active)?;
            d.set_item("busy_seconds", st.busy_ns as f64 / 1e9)?;
            d.set_item("ring_frames", st.ring_frames)?;
            d.set_item("ring_bytes", st.ring_bytes)?;
            Ok(d)
        }

        /// Stop after the frame being read (the thread ends when FFmpeg's pipe closes).
        fn close(&self) {
            self.0.close()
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
