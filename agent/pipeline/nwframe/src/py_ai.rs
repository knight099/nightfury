//! Python bindings for the inference engine, tracking, encoding and re-ID.
//! Frames cross as numpy arrays; Python's lock is released for every
//! heavy call (preprocess, inference wait, decode, encode, describe).

use numpy::ndarray::{Array1, Array2};
use numpy::{IntoPyArray, PyArray1, PyArray2, PyReadonlyArray1, PyReadonlyArray2, PyReadonlyArray3};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::detect::{self, Engine, POSE_ROW};
use crate::encode;
use crate::reid;
use crate::track::{self, Anchor, Box4};

/// A frame's bytes, readable without Python's lock: a pointer into the
/// numpy buffer, valid while the readonly borrow is held by the caller
/// (numpy marks it non-writeable for that time), or an owned copy when the
/// array is not contiguous.
struct FrameRef {
    ptr: usize,
    len: usize,
    w: usize,
    h: usize,
    _owned: Option<Vec<u8>>,
}

impl FrameRef {
    fn new(frame: &PyReadonlyArray3<'_, u8>) -> PyResult<FrameRef> {
        let view = frame.as_array();
        let s = view.shape();
        if s[2] != 3 {
            return Err(PyValueError::new_err("expected an HxWx3 uint8 BGR frame"));
        }
        let (h, w) = (s[0], s[1]);
        match view.as_slice() {
            Some(sl) => Ok(FrameRef { ptr: sl.as_ptr() as usize, len: sl.len(), w, h, _owned: None }),
            None => {
                let v: Vec<u8> = view.iter().copied().collect();
                Ok(FrameRef { ptr: v.as_ptr() as usize, len: v.len(), w, h, _owned: Some(v) })
            }
        }
    }

    fn bytes(&self) -> &[u8] {
        // SAFETY: see the struct doc; the buffer outlives every use, which
        // all happen inside the calling method.
        unsafe { std::slice::from_raw_parts(self.ptr as *const u8, self.len) }
    }
}

fn err<E: std::fmt::Display>(e: E) -> PyErr {
    PyRuntimeError::new_err(e.to_string())
}

/// Load onnxruntime once; ``intra_threads`` sizes the thread pool every
/// model shares (0 = one per core).
#[pyfunction]
#[pyo3(signature = (lib_path, intra_threads=0))]
fn init_onnxruntime(lib_path: &str, intra_threads: usize) -> PyResult<()> {
    detect::init_runtime(lib_path, intra_threads).map_err(err)
}

#[derive(PartialEq, Clone, Copy)]
enum Kind {
    Detect,
    Pose,
}

/// One model shared by every camera. ``detect(frame)`` returns float32 rows:
/// detect ``[x1, y1, x2, y2, conf, class]``; pose ``[x1, y1, x2, y2, conf,
/// (kx, ky, kc) x 17, label_index, lying]``.
#[pyclass(frozen)]
struct Detector {
    engine: Engine,
    kind: Kind,
    score: f32,
    iou: f32,
    kp_conf: f32,
}

#[pymethods]
impl Detector {
    #[new]
    #[pyo3(signature = (model_path, kind="detect", input_size=640, max_batch=8,
                        score_threshold=0.25, iou_threshold=0.45, keypoint_confidence=0.3,
                        provider="cpu"))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>, model_path: &str, kind: &str, input_size: usize, max_batch: usize,
        score_threshold: f32, iou_threshold: f32, keypoint_confidence: f32, provider: &str,
    ) -> PyResult<Self> {
        check_provider(provider)?;
        let kind = match kind {
            "detect" => Kind::Detect,
            "pose" => Kind::Pose,
            k => return Err(PyValueError::new_err(format!("kind {k}: detect or pose"))),
        };
        let engine = py
            .detach(|| Engine::open(model_path, Some((input_size, input_size)), max_batch, provider))
            .map_err(err)?;
        if kind == Kind::Pose && (engine.out_shape.len() != 3 || engine.out_shape[1] != POSE_ROW as i64) {
            return Err(PyValueError::new_err(format!("pose model output {:?} is not (N, 56, anchors)", engine.out_shape)));
        }
        if kind == Kind::Detect && engine.out_shape.last() != Some(&6) {
            return Err(PyValueError::new_err(format!("detect model output {:?} is not (N, K, 6)", engine.out_shape)));
        }
        Ok(Detector { engine, kind, score: score_threshold, iou: iou_threshold, kp_conf: keypoint_confidence })
    }

    #[getter]
    fn max_batch(&self) -> usize {
        self.engine.max_batch
    }

    /// The execution provider that took the model (``cpu``, ``cuda``,
    /// ``openvino``...; ``cpu (<why>)`` when the one asked for failed).
    #[getter]
    fn provider(&self) -> String {
        self.engine.provider.clone()
    }

    fn detect<'py>(&self, py: Python<'py>, frame: PyReadonlyArray3<'py, u8>) -> PyResult<Bound<'py, PyArray2<f32>>> {
        let f = FrameRef::new(&frame)?;
        let size = self.engine.size;
        let rows: Result<(usize, Vec<f32>), String> = py.detach(|| {
            let mut input = vec![0f32; 3 * size * size];
            let lb = detect::preprocess(f.bytes(), f.w, f.h, size, &mut input);
            let out = self.engine.infer(input)?;
            Ok(match self.kind {
                Kind::Detect => {
                    let d = detect::decode_detections(&out, &lb, f.w, f.h, self.score);
                    (6, d.into_iter().flatten().collect())
                }
                Kind::Pose => {
                    let n_anchor = self.engine.out_shape[2] as usize;
                    let p = detect::decode_poses(&out, n_anchor, &lb, f.w, f.h, self.score, self.iou);
                    let mut flat = Vec::with_capacity(p.len() * (POSE_ROW + 2));
                    for r in p {
                        let kps = &r[5..];
                        let label = detect::classify_pose(kps, self.kp_conf) as f32;
                        let lying = detect::is_lying(r[0] as i64, r[1] as i64, r[2] as i64, r[3] as i64, kps, self.kp_conf);
                        flat.extend_from_slice(&r);
                        flat.push(label);
                        flat.push(if lying { 1.0 } else { 0.0 });
                    }
                    (POSE_ROW + 2, flat)
                }
            })
        });
        let (cols, flat) = rows.map_err(err)?;
        let n = flat.len() / cols;
        Ok(Array2::from_shape_vec((n, cols), flat).map_err(err)?.into_pyarray(py))
    }

    /// ``(runs, frames, largest_batch, busy_seconds)``.
    fn stats(&self) -> (u64, u64, usize, f64) {
        self.engine.stats()
    }
}

fn check_provider(p: &str) -> PyResult<()> {
    if detect::PROVIDERS.contains(&p) {
        Ok(())
    } else {
        Err(PyValueError::new_err(format!("provider {p}: one of {:?}", detect::PROVIDERS)))
    }
}

/// A person re-ID network (OSNet-style: one RGB crop in, one feature vector
/// out) on the shared engine. ``embed(frame, boxes)`` crops each ``[x1, y1,
/// x2, y2]`` box, resizes it to the network input, normalises and runs every
/// crop of the call in one batch. Rows come back L2-normalised.
#[pyclass(frozen)]
struct Embedder {
    engine: Engine,
    mean: [f32; 3],
    std: [f32; 3],
}

#[pymethods]
impl Embedder {
    #[new]
    #[pyo3(signature = (model_path, height=256, width=128, max_batch=16,
                        mean=(0.485, 0.456, 0.406), std=(0.229, 0.224, 0.225), provider="cpu"))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>, model_path: &str, height: usize, width: usize, max_batch: usize,
        mean: (f32, f32, f32), std: (f32, f32, f32), provider: &str,
    ) -> PyResult<Self> {
        check_provider(provider)?;
        let engine = py
            .detach(|| Engine::open(model_path, Some((height, width)), max_batch, provider))
            .map_err(err)?;
        Ok(Embedder { engine, mean: [mean.0, mean.1, mean.2], std: [std.0, std.1, std.2] })
    }

    #[getter]
    fn dim(&self) -> usize {
        self.engine.out_per_item
    }

    #[getter]
    fn max_batch(&self) -> usize {
        self.engine.max_batch
    }

    #[getter]
    fn provider(&self) -> String {
        self.engine.provider.clone()
    }

    fn embed<'py>(
        &self, py: Python<'py>, frame: PyReadonlyArray3<'py, u8>, boxes: PyReadonlyArray2<'py, i64>,
    ) -> PyResult<Bound<'py, PyArray2<f32>>> {
        let f = FrameRef::new(&frame)?;
        let b = boxes.as_array();
        if b.nrows() > 0 && b.ncols() != 4 {
            return Err(PyValueError::new_err("expected an Nx4 int64 xyxy array"));
        }
        let mut rects = Vec::with_capacity(b.nrows());
        for r in b.rows() {
            let x1 = r[0].clamp(0, f.w as i64) as usize;
            let y1 = r[1].clamp(0, f.h as i64) as usize;
            let x2 = r[2].clamp(0, f.w as i64) as usize;
            let y2 = r[3].clamp(0, f.h as i64) as usize;
            if x2 <= x1 || y2 <= y1 {
                return Err(PyValueError::new_err(format!("empty box {:?}", [r[0], r[1], r[2], r[3]])));
            }
            rects.push([x1, y1, x2, y2]);
        }
        let dim = self.engine.out_per_item;
        let (h, w, mean, std) = (self.engine.in_h, self.engine.in_w, self.mean, self.std);
        let max_batch = self.engine.max_batch.max(1);
        let flat: Result<Vec<f32>, String> = py.detach(|| {
            let mut flat = Vec::with_capacity(rects.len() * dim);
            for chunk in rects.chunks(max_batch) {
                let inputs: Vec<Vec<f32>> =
                    chunk.iter().map(|r| detect::embed_input(f.bytes(), f.w, *r, w, h, mean, std)).collect();
                for mut v in self.engine.infer_many(inputs)? {
                    let n = v.iter().map(|x| x * x).sum::<f32>().sqrt();
                    if n > 1e-9 {
                        v.iter_mut().for_each(|x| *x /= n);
                    }
                    flat.extend_from_slice(&v);
                }
            }
            Ok(flat)
        });
        let flat = flat.map_err(err)?;
        let n = flat.len() / dim.max(1);
        Ok(Array2::from_shape_vec((n, dim), flat).map_err(err)?.into_pyarray(py))
    }

    fn stats(&self) -> (u64, u64, usize, f64) {
        self.engine.stats()
    }
}

fn boxes_of(a: &PyReadonlyArray2<'_, f64>) -> PyResult<Vec<Box4>> {
    let v = a.as_array();
    if v.ncols() != 4 && v.nrows() > 0 {
        return Err(PyValueError::new_err("expected an Nx4 xyxy array"));
    }
    Ok(v.rows().into_iter().map(|r| [r[0], r[1], r[2], r[3]]).collect())
}

fn anchors_of(names: Vec<String>) -> PyResult<Vec<Anchor>> {
    names.iter().map(|n| Anchor::parse(n).ok_or_else(|| PyValueError::new_err(format!("unknown anchor {n}")))).collect()
}

/// ByteTrack + DetectionsSmoother. ``update(xyxy, confidence)`` returns
/// ``(xyxy, confidence, tracker_id)`` of the tracked (and, with
/// ``smooth_length`` > 0, smoothed) detections.
#[pyclass]
struct Tracker {
    bt: track::ByteTrack,
    smoother: Option<track::Smoother>,
}

#[pymethods]
impl Tracker {
    #[new]
    #[pyo3(signature = (track_activation_threshold=0.25, lost_track_buffer=30, minimum_matching_threshold=0.8,
                        frame_rate=30, minimum_consecutive_frames=1, smooth_length=3))]
    fn new(track_activation_threshold: f64, lost_track_buffer: u32, minimum_matching_threshold: f64, frame_rate: u32,
           minimum_consecutive_frames: u32, smooth_length: usize) -> Self {
        Tracker {
            bt: track::ByteTrack::new(track_activation_threshold, lost_track_buffer, minimum_matching_threshold, frame_rate, minimum_consecutive_frames),
            smoother: if smooth_length > 0 { Some(track::Smoother::new(smooth_length)) } else { None },
        }
    }

    /// ``smooth=False`` advances the tracker only, leaving the smoother as
    /// it was (what the Python callers do on a frame with no detections).
    #[allow(clippy::type_complexity)]
    #[pyo3(signature = (xyxy, confidence, smooth=true))]
    fn update<'py>(
        &mut self, py: Python<'py>, xyxy: PyReadonlyArray2<'py, f64>, confidence: PyReadonlyArray1<'py, f64>, smooth: bool,
    ) -> PyResult<(Bound<'py, PyArray2<f64>>, Bound<'py, PyArray1<f64>>, Bound<'py, PyArray1<i64>>)> {
        let boxes = boxes_of(&xyxy)?;
        let conf: Vec<f64> = confidence.as_array().iter().copied().collect();
        if conf.len() != boxes.len() {
            return Err(PyValueError::new_err("xyxy and confidence lengths differ"));
        }
        let ids = self.bt.update(&boxes, &conf);
        let tracked: Vec<(Box4, f64, i64)> =
            boxes.iter().zip(&conf).zip(&ids).filter(|(_, &id)| id != -1).map(|((b, &c), &id)| (*b, c, id)).collect();
        let out = match &mut self.smoother {
            Some(s) if smooth => s.update(&tracked),
            _ => tracked,
        };
        let n = out.len();
        let flat: Vec<f64> = out.iter().flat_map(|o| o.0).collect();
        Ok((
            Array2::from_shape_vec((n, 4), flat).map_err(err)?.into_pyarray(py),
            Array1::from_vec(out.iter().map(|o| o.1).collect()).into_pyarray(py),
            Array1::from_vec(out.iter().map(|o| o.2).collect()).into_pyarray(py),
        ))
    }
}

/// supervision LineZone: directional crossings of tracked boxes.
#[pyclass]
struct LineCounter(track::LineZone);

#[pymethods]
impl LineCounter {
    #[new]
    #[pyo3(signature = (x1, y1, x2, y2, anchors=vec!["BOTTOM_CENTER".to_string()], minimum_crossing_threshold=1))]
    fn new(x1: f64, y1: f64, x2: f64, y2: f64, anchors: Vec<String>, minimum_crossing_threshold: usize) -> PyResult<Self> {
        Ok(LineCounter(track::LineZone::new(x1, y1, x2, y2, anchors_of(anchors)?, minimum_crossing_threshold).map_err(PyValueError::new_err)?))
    }

    fn trigger(&mut self, xyxy: PyReadonlyArray2<'_, f64>, tracker_id: PyReadonlyArray1<'_, i64>) -> PyResult<(Vec<bool>, Vec<bool>)> {
        let boxes = boxes_of(&xyxy)?;
        let ids: Vec<i64> = tracker_id.as_array().iter().copied().collect();
        if ids.len() != boxes.len() {
            return Err(PyValueError::new_err("xyxy and tracker_id lengths differ"));
        }
        Ok(self.0.trigger(&boxes, &ids))
    }

    #[getter]
    fn in_count(&self) -> u64 {
        self.0.in_count
    }

    #[getter]
    fn out_count(&self) -> u64 {
        self.0.out_count
    }
}

/// supervision PolygonZone membership (``trigger(xyxy) -> list[bool]``).
#[pyclass(frozen)]
struct PolygonZone(track::PolygonZone);

#[pymethods]
impl PolygonZone {
    #[new]
    #[pyo3(signature = (points, anchors=vec!["BOTTOM_CENTER".to_string()]))]
    fn new(points: Vec<(f64, f64)>, anchors: Vec<String>) -> PyResult<Self> {
        Ok(PolygonZone(track::PolygonZone::new(&points, anchors_of(anchors)?).map_err(PyValueError::new_err)?))
    }

    fn trigger(&self, xyxy: PyReadonlyArray2<'_, f64>) -> PyResult<Vec<bool>> {
        Ok(self.0.trigger(&boxes_of(&xyxy)?))
    }
}

#[pyfunction]
fn point_in_polygon(x: f64, y: f64, points: Vec<(f64, f64)>) -> bool {
    track::point_in_polygon(x, y, &points)
}

#[pyfunction]
fn classify_pose(keypoints: Vec<(f32, f32, f32)>, min_confidence: f32) -> PyResult<&'static str> {
    if keypoints.len() != detect::NUM_KP {
        return Err(PyValueError::new_err("expected 17 keypoints"));
    }
    let flat: Vec<f32> = keypoints.iter().flat_map(|k| [k.0, k.1, k.2]).collect();
    Ok(detect::POSE_LABELS[detect::classify_pose(&flat, min_confidence)])
}

/// person_down.is_lying on an integer box and 17 (x, y, conf) keypoints.
#[pyfunction]
fn is_lying(x1: i64, y1: i64, x2: i64, y2: i64, keypoints: Vec<(f32, f32, f32)>, min_confidence: f32) -> PyResult<bool> {
    if keypoints.len() != detect::NUM_KP {
        return Err(PyValueError::new_err("expected 17 keypoints"));
    }
    let flat: Vec<f32> = keypoints.iter().flat_map(|k| [k.0, k.1, k.2]).collect();
    Ok(detect::is_lying(x1, y1, x2, y2, &flat, min_confidence))
}

#[pyfunction]
fn encode_webp<'py>(py: Python<'py>, frame: PyReadonlyArray3<'py, u8>, quality: f32) -> PyResult<Bound<'py, PyBytes>> {
    let f = FrameRef::new(&frame)?;
    let out = py.detach(|| encode::webp(f.bytes(), f.w, f.h, quality));
    Ok(PyBytes::new(py, &out))
}

#[pyfunction]
fn encode_jpeg<'py>(py: Python<'py>, frame: PyReadonlyArray3<'py, u8>, quality: u8) -> PyResult<Bound<'py, PyBytes>> {
    let f = FrameRef::new(&frame)?;
    let out = py.detach(|| encode::jpeg(f.bytes(), f.w, f.h, quality));
    Ok(PyBytes::new(py, &out))
}

/// Boxes ``(x1, y1, x2, y2, label)`` drawn on a copy of the frame, as WebP.
#[pyfunction]
fn annotate_webp<'py>(
    py: Python<'py>, frame: PyReadonlyArray3<'py, u8>, boxes: Vec<(i64, i64, i64, i64, String)>, quality: f32,
) -> PyResult<Bound<'py, PyBytes>> {
    let f = FrameRef::new(&frame)?;
    let out = py.detach(|| {
        let mut img = f.bytes().to_vec();
        encode::annotate(&mut img, f.w, f.h, &boxes);
        encode::webp(&img, f.w, f.h, quality)
    });
    Ok(PyBytes::new(py, &out))
}

/// The stripes-v2 re-ID vector of one BGR person crop.
#[pyfunction]
fn stripes_vector<'py>(py: Python<'py>, crop: PyReadonlyArray3<'py, u8>) -> PyResult<Bound<'py, PyArray1<f32>>> {
    let f = FrameRef::new(&crop)?;
    if f.w == 0 || f.h == 0 {
        return Err(PyValueError::new_err("empty crop"));
    }
    let v = py.detach(|| reid::stripes_vector(f.bytes(), f.w, f.h));
    Ok(Array1::from_vec(v).into_pyarray(py))
}

/// Plate reading on vehicle boxes (see `skills.rs`).
#[pyclass(frozen)]
struct PlateReader {
    inner: crate::skills::PlateReader,
}

#[pymethods]
impl PlateReader {
    #[new]
    #[pyo3(signature = (ocr_model, alphabet, pad="_", detector_model=None, provider="cpu"))]
    fn new(ocr_model: &str, alphabet: &str, pad: &str, detector_model: Option<&str>, provider: &str) -> PyResult<Self> {
        check_provider(provider)?;
        let pad = pad.chars().next().unwrap_or('_');
        crate::skills::PlateReader::open(detector_model, ocr_model, alphabet, pad, provider).map(|inner| PlateReader { inner }).map_err(err)
    }

    /// One reading per box: ``(text, confidence)`` or None.
    fn read(&self, py: Python<'_>, frame: PyReadonlyArray3<'_, u8>, boxes: Vec<(f64, f64, f64, f64)>) -> PyResult<Vec<Option<(String, f32)>>> {
        let f = FrameRef::new(&frame)?;
        let b: Vec<[f64; 4]> = boxes.into_iter().map(|x| [x.0, x.1, x.2, x.3]).collect();
        Ok(py.detach(|| self.inner.read(f.bytes(), f.w, f.h, &b)))
    }
}

/// Open-vocabulary detector with its own class names.
#[pyclass(frozen)]
struct OpenVocab {
    inner: crate::skills::OpenVocab,
}

#[pymethods]
impl OpenVocab {
    #[new]
    #[pyo3(signature = (model, classes, provider="cpu"))]
    fn new(model: &str, classes: Vec<String>, provider: &str) -> PyResult<Self> {
        check_provider(provider)?;
        crate::skills::OpenVocab::open(model, classes, provider).map(|inner| OpenVocab { inner }).map_err(err)
    }

    fn knows(&self, class_name: &str) -> bool {
        self.inner.knows(class_name)
    }

    /// ``[(class, confidence, (x1, y1, x2, y2))]`` of the wanted classes.
    fn detect(&self, py: Python<'_>, frame: PyReadonlyArray3<'_, u8>, wanted: Vec<String>) -> PyResult<Vec<(String, f32, (f32, f32, f32, f32))>> {
        let f = FrameRef::new(&frame)?;
        let rows = py.detach(|| self.inner.detect(f.bytes(), f.w, f.h, &wanted)).map_err(err)?;
        Ok(rows.into_iter().map(|(c, p, b)| (c, p, (b[0], b[1], b[2], b[3]))).collect())
    }
}

/// Scene / text-prompt similarity.
#[pyclass(frozen)]
struct SceneEmbedder {
    inner: crate::skills::SceneEmbedder,
}

#[pymethods]
impl SceneEmbedder {
    #[new]
    #[pyo3(signature = (model, prompts_json, provider="cpu"))]
    fn new(model: &str, prompts_json: &str, provider: &str) -> PyResult<Self> {
        check_provider(provider)?;
        crate::skills::SceneEmbedder::open(model, prompts_json, provider).map(|inner| SceneEmbedder { inner }).map_err(err)
    }

    fn score(&self, py: Python<'_>, frame: PyReadonlyArray3<'_, u8>, wanted: Vec<String>) -> PyResult<std::collections::BTreeMap<String, f64>> {
        let f = FrameRef::new(&frame)?;
        py.detach(|| self.inner.score(f.bytes(), f.w, f.h, &wanted)).map_err(err)
    }
}

/// Audio classifier (log-mel patch -> class scores; see `audio.rs`).
#[pyclass(frozen)]
struct AudioClassifier {
    inner: crate::audio::Classifier,
}

#[pymethods]
impl AudioClassifier {
    #[new]
    #[pyo3(signature = (model, labels, provider="cpu"))]
    fn new(model: &str, labels: Vec<String>, provider: &str) -> PyResult<Self> {
        check_provider(provider)?;
        crate::audio::Classifier::open(model, labels, provider).map(|inner| AudioClassifier { inner }).map_err(err)
    }

    /// ``[(class, score)]`` at or above ``min_score`` for 0.96 s of 16 kHz mono float samples.
    #[pyo3(signature = (samples, min_score=0.3))]
    fn classify(&self, py: Python<'_>, samples: PyReadonlyArray1<'_, f32>, min_score: f32) -> PyResult<Vec<(String, f64)>> {
        let x = samples.as_slice()?.to_vec();
        py.detach(|| self.inner.classify(&x, min_score)).map_err(err)
    }
}

/// Level-jump onset detector over per-hop dBFS levels.
#[pyclass]
struct AudioOnset {
    inner: crate::audio::Onset,
}

#[pymethods]
impl AudioOnset {
    #[new]
    #[pyo3(signature = (keep=21, threshold_db=12.0, floor_db=-50.0))]
    fn new(keep: usize, threshold_db: f64, floor_db: f64) -> Self {
        AudioOnset { inner: crate::audio::Onset::new(keep, threshold_db, floor_db) }
    }

    fn update(&mut self, level_db: f64) -> bool {
        self.inner.update(level_db)
    }
}

#[pyfunction]
fn audio_rms_db(samples: PyReadonlyArray1<'_, f32>) -> PyResult<f64> {
    Ok(crate::audio::rms_db(samples.as_slice()?))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<AudioClassifier>()?;
    m.add_class::<AudioOnset>()?;
    m.add_function(wrap_pyfunction!(audio_rms_db, m)?)?;
    m.add("AUDIO_PATCH_SAMPLES", crate::audio::PATCH_SAMPLES)?;
    m.add_class::<PlateReader>()?;
    m.add_class::<OpenVocab>()?;
    m.add_class::<SceneEmbedder>()?;
    m.add_function(wrap_pyfunction!(init_onnxruntime, m)?)?;
    m.add_class::<Detector>()?;
    m.add_class::<Embedder>()?;
    m.add("PROVIDERS", detect::PROVIDERS.to_vec())?;
    m.add_class::<Tracker>()?;
    m.add_class::<LineCounter>()?;
    m.add_class::<PolygonZone>()?;
    m.add_function(wrap_pyfunction!(point_in_polygon, m)?)?;
    m.add_function(wrap_pyfunction!(classify_pose, m)?)?;
    m.add_function(wrap_pyfunction!(is_lying, m)?)?;
    m.add_function(wrap_pyfunction!(encode_webp, m)?)?;
    m.add_function(wrap_pyfunction!(encode_jpeg, m)?)?;
    m.add_function(wrap_pyfunction!(annotate_webp, m)?)?;
    m.add_function(wrap_pyfunction!(stripes_vector, m)?)?;
    m.add("POSE_LABELS", detect::POSE_LABELS.to_vec())?;
    Ok(())
}
