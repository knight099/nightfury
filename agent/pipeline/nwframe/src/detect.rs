//! YOLO on onnxruntime: letterbox + normalise, one shared inference thread
//! that batches whatever requests are waiting, end-to-end detection decode,
//! raw pose decode + NMS, and the pose heuristics.
//!
//! Every camera's request is preprocessed and decoded on the caller's own
//! thread; only `Session::run` happens on the engine thread, so N cameras
//! never run N inferences at once and fight over the same cores (what the
//! Python path does when each camera calls `session.run` from its own
//! worker thread).

use std::collections::VecDeque;
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;

use ort::environment::{Environment, GlobalThreadPoolOptions};
use ort::session::Session;
use ort::value::Tensor;

pub const PAD_VALUE: u8 = 114;

static ENV: OnceLock<Environment> = OnceLock::new();

/// One inference at a time across every model on the box. Each session's
/// thread pool already spans all cores; two running at once (YOLO and pose)
/// oversubscribe them and both get slower than running back to back.
static RUN_LOCK: Mutex<()> = Mutex::new(());

/// Load onnxruntime from `lib_path` (the shared library the Python
/// `onnxruntime` wheel ships) once per process. Every model shares one
/// intra-op thread pool of `intra_threads` (0 = one per core), so YOLO and
/// pose never run two all-core pools on the same cores.
pub fn init_runtime(lib_path: &str, intra_threads: usize) -> Result<(), String> {
    if ENV.get().is_some() {
        return Ok(());
    }
    // Load the library first: building the pool options calls into it.
    let builder = ort::init_from(lib_path).map_err(|e| format!("load {lib_path}: {e}"))?;
    // No busy-waiting between runs: frames arrive a few per second per
    // camera, so spinning threads would burn cores the frame loops need.
    let spin = std::env::var("NWFRAME_ORT_SPIN").map(|v| v == "1").unwrap_or(false);
    let mut pool = GlobalThreadPoolOptions::default().with_spin_control(spin).map_err(|e| e.to_string())?;
    if intra_threads > 0 {
        pool = pool.with_intra_threads(intra_threads).map_err(|e| e.to_string())?;
    }
    let env = builder
        .with_name("nwframe")
        .with_global_thread_pool(pool)
        .build()
        .map_err(|e| e.to_string())?;
    let _ = ENV.set(env);
    Ok(())
}

// ----------------------------------------------------------------------------
// Letterbox
// ----------------------------------------------------------------------------

#[derive(Clone, Copy, Debug)]
pub struct Letterbox {
    pub scale: f32,
    pub pad_x: usize,
    pub pad_y: usize,
    pub new_w: usize,
    pub new_h: usize,
}

pub fn letterbox_params(w: usize, h: usize, size: usize) -> Letterbox {
    let scale = (size as f64 / h as f64).min(size as f64 / w as f64);
    // Python's round() is banker's rounding; the sizes here are never .5.
    let new_w = ((w as f64 * scale).round() as usize).max(1);
    let new_h = ((h as f64 * scale).round() as usize).max(1);
    Letterbox { scale: scale as f32, pad_x: (size - new_w) / 2, pad_y: (size - new_h) / 2, new_w, new_h }
}

/// OpenCV-style bilinear tables (INTER_LINEAR, pixel centres aligned,
/// 11-bit fixed point): source index and weight of the left/top neighbour.
fn linear_table(src: usize, dst: usize) -> Vec<(usize, i32)> {
    let scale = src as f64 / dst as f64;
    (0..dst)
        .map(|d| {
            let f = (d as f64 + 0.5) * scale - 0.5;
            let mut s = f.floor() as isize;
            let mut frac = f - s as f64;
            if s < 0 {
                s = 0;
                frac = 0.0;
            }
            if s as usize >= src - 1 {
                s = src as isize - 1;
                frac = 0.0;
            }
            let w1 = (frac * 2048.0).round() as i32;
            (s as usize, 2048 - w1)
        })
        .collect()
}

/// Letterbox a BGR frame into `out` (size*size*3 floats, CHW RGB, 0-1):
/// the Python path's `cv2.resize` + pad 114 + BGR->RGB + /255 + transpose.
pub fn preprocess(bgr: &[u8], w: usize, h: usize, size: usize, out: &mut [f32]) -> Letterbox {
    let lb = letterbox_params(w, h, size);
    let plane = size * size;
    let pad = PAD_VALUE as f32 / 255.0;
    // Padding only where the image does not go.
    for c in 0..3 {
        let p = &mut out[c * plane..(c + 1) * plane];
        p[..lb.pad_y * size].fill(pad);
        p[(lb.pad_y + lb.new_h) * size..].fill(pad);
        if lb.pad_x > 0 || lb.new_w < size {
            for y in lb.pad_y..lb.pad_y + lb.new_h {
                p[y * size..y * size + lb.pad_x].fill(pad);
                p[y * size + lb.pad_x + lb.new_w..(y + 1) * size].fill(pad);
            }
        }
    }
    let xs = linear_table(w, lb.new_w);
    let ys = linear_table(h, lb.new_h);
    // 255 * 2048 * 2048 < 2^31: the whole sum fits in i32.
    let lut: Vec<f32> = (0..256).map(|v| v as f32 / 255.0).collect();
    let nw = lb.new_w;
    let mut row0 = vec![0i32; nw * 3];
    let mut row1 = vec![0i32; nw * 3];
    let hrow = |y: usize, dst: &mut [i32]| {
        let src = &bgr[y * w * 3..(y + 1) * w * 3];
        for (dx, &(sx, w0)) in xs.iter().enumerate() {
            let a = sx * 3;
            let b = if sx + 1 < w { a + 3 } else { a };
            let w1 = 2048 - w0;
            let d = &mut dst[dx * 3..dx * 3 + 3];
            d[0] = src[a] as i32 * w0 + src[b] as i32 * w1;
            d[1] = src[a + 1] as i32 * w0 + src[b + 1] as i32 * w1;
            d[2] = src[a + 2] as i32 * w0 + src[b + 2] as i32 * w1;
        }
    };
    let (plane_r, rest) = out.split_at_mut(plane);
    let (plane_g, plane_b) = rest.split_at_mut(plane);
    let mut cached: (usize, usize) = (usize::MAX, usize::MAX);
    for (dy, &(sy, wy0)) in ys.iter().enumerate() {
        let sy1 = if sy + 1 < h { sy + 1 } else { sy };
        if cached != (sy, sy1) {
            if cached.1 == sy {
                std::mem::swap(&mut row0, &mut row1);
            } else {
                hrow(sy, &mut row0);
            }
            hrow(sy1, &mut row1);
            cached = (sy, sy1);
        }
        let wy1 = 2048 - wy0;
        let o = (dy + lb.pad_y) * size + lb.pad_x;
        // Planes are RGB: B lands in plane 2, R in plane 0.
        let (pr, pg, pb) = (&mut plane_r[o..o + nw], &mut plane_g[o..o + nw], &mut plane_b[o..o + nw]);
        for dx in 0..nw {
            let i = dx * 3;
            let v = |c: usize| (((row0[i + c] * wy0 + row1[i + c] * wy1) + (1 << 21)) >> 22).clamp(0, 255) as usize;
            pb[dx] = lut[v(0)];
            pg[dx] = lut[v(1)];
            pr[dx] = lut[v(2)];
        }
    }
    lb
}

/// `cv2.resize(INTER_LINEAR)` of the BGR region `(x, y, cw, ch)` of a frame
/// `stride` pixels wide, to `nw` x `nh`, same 11-bit fixed point.
pub fn resize_region(bgr: &[u8], stride: usize, x: usize, y: usize, cw: usize, ch: usize, nw: usize, nh: usize) -> Vec<u8> {
    let xs = linear_table(cw, nw);
    let ys = linear_table(ch, nh);
    let mut out = vec![0u8; nw * nh * 3];
    let mut row0 = vec![0i32; nw * 3];
    let mut row1 = vec![0i32; nw * 3];
    let hrow = |sy: usize, dst: &mut [i32]| {
        let base = ((y + sy) * stride + x) * 3;
        let src = &bgr[base..base + cw * 3];
        for (dx, &(sx, w0)) in xs.iter().enumerate() {
            let a = sx * 3;
            let b = if sx + 1 < cw { a + 3 } else { a };
            let w1 = 2048 - w0;
            for c in 0..3 {
                dst[dx * 3 + c] = src[a + c] as i32 * w0 + src[b + c] as i32 * w1;
            }
        }
    };
    for (dy, &(sy, wy0)) in ys.iter().enumerate() {
        let sy1 = if sy + 1 < ch { sy + 1 } else { sy };
        hrow(sy, &mut row0);
        hrow(sy1, &mut row1);
        let wy1 = 2048 - wy0;
        let o = &mut out[dy * nw * 3..(dy + 1) * nw * 3];
        for i in 0..nw * 3 {
            o[i] = (((row0[i] * wy0 + row1[i] * wy1) + (1 << 21)) >> 22).clamp(0, 255) as u8;
        }
    }
    out
}

/// Re-ID network input: resize the crop to `nw` x `nh`, RGB, /255,
/// `(v - mean) / std` per channel, CHW (the Python path's cv2/numpy steps).
pub fn embed_input(bgr: &[u8], stride: usize, b: [usize; 4], nw: usize, nh: usize, mean: [f32; 3], std: [f32; 3]) -> Vec<f32> {
    let (x1, y1, x2, y2) = (b[0], b[1], b[2], b[3]);
    let px = resize_region(bgr, stride, x1, y1, x2 - x1, y2 - y1, nw, nh);
    let plane = nw * nh;
    let mut out = vec![0f32; 3 * plane];
    for i in 0..plane {
        for c in 0..3 {
            // plane c is RGB channel c = BGR channel 2 - c
            let v = px[i * 3 + 2 - c] as f32 / 255.0;
            out[c * plane + i] = (v - mean[c]) / std[c];
        }
    }
    out
}

// ----------------------------------------------------------------------------
// Engine
// ----------------------------------------------------------------------------

struct Job {
    input: Vec<f32>,
    done: Arc<(Mutex<Option<Result<Vec<f32>, String>>>, Condvar)>,
}

struct Queue {
    jobs: VecDeque<Job>,
    closed: bool,
}

pub struct EngineStats {
    pub runs: u64,
    pub frames: u64,
    pub max_batch_seen: usize,
    pub busy_seconds: f64,
}

pub struct Engine {
    queue: Arc<(Mutex<Queue>, Condvar)>,
    stats: Arc<Mutex<EngineStats>>,
    pub size: usize,
    pub in_h: usize,
    pub in_w: usize,
    /// Input channels (3 for every stock model; 1 for a grey OCR model).
    pub in_c: usize,
    pub provider: String,
    pub max_batch: usize,
    pub out_per_item: usize,
    pub out_shape: Vec<i64>,
}

/// Execution provider for a model: `cpu` (default) or one onnxruntime can
/// load from the same library: `cuda` (NVIDIA), `openvino` (Intel CPU / iGPU /
/// NPU), `coreml` (Apple), `directml` (Windows GPU), `xnnpack` (ARM CPU).
/// `auto` tries the ones built for this platform in that order. A provider
/// the library or the machine lacks falls back to CPU; `Engine::provider`
/// says which one runs.
fn provider_dispatch(name: &str) -> Option<ort::ep::ExecutionProviderDispatch> {
    use ort::ep;
    let ov_device = std::env::var("OPENVINO_DEVICE").unwrap_or_else(|_| "AUTO".into());
    Some(match name {
        "cuda" => ep::CUDA::default().build().error_on_failure(),
        "openvino" => ep::OpenVINO::default().with_device_type(ov_device).build().error_on_failure(),
        "coreml" => ep::CoreML::default().build().error_on_failure(),
        "directml" => ep::DirectML::default().build().error_on_failure(),
        "xnnpack" => ep::XNNPACK::default().build().error_on_failure(),
        _ => return None,
    })
}

pub const PROVIDERS: [&str; 7] = ["auto", "cpu", "cuda", "openvino", "coreml", "directml", "xnnpack"];

fn auto_order() -> &'static [&'static str] {
    if cfg!(target_os = "macos") {
        &["coreml"]
    } else if cfg!(target_os = "windows") {
        &["cuda", "directml", "openvino"]
    } else {
        &["cuda", "openvino"]
    }
}

/// Open `model_path` on the first provider in `wanted` that loads, else CPU.
/// Returns the session and the name of the provider that took it.
fn open_session(env: &Environment, model_path: &str, wanted: &str) -> Result<(Session, String), String> {
    let order: Vec<&str> = match wanted {
        "" | "cpu" => vec![],
        "auto" => auto_order().to_vec(),
        other => vec![other],
    };
    let mut why = Vec::new();
    for name in order {
        let Some(ep) = provider_dispatch(name) else {
            why.push(format!("{name}: unknown provider"));
            continue;
        };
        let attempt = Session::builder(env)
            .map_err(|e| e.to_string())
            .and_then(|b| b.with_execution_providers([ep]).map_err(|e| e.to_string()))
            .and_then(|mut b| b.commit_from_file(model_path).map_err(|e| e.to_string()));
        match attempt {
            Ok(s) => return Ok((s, name.to_string())),
            Err(e) => why.push(format!("{name}: {e}")),
        }
    }
    let session = Session::builder(env)
        .map_err(|e| e.to_string())?
        .commit_from_file(model_path)
        .map_err(|e| e.to_string())?;
    let label = if why.is_empty() { "cpu".to_string() } else { format!("cpu ({})", why.join("; ")) };
    Ok((session, label))
}

impl Engine {
    /// Square letterbox input (YOLO).
    pub fn new(model_path: &str, size: usize, max_batch: usize) -> Result<Engine, String> {
        Engine::open(model_path, Some((size, size)), max_batch, "cpu")
    }

    /// `input_hw`: the input height/width when the model leaves them
    /// dynamic (otherwise read from the model). `provider`: see `PROVIDERS`.
    pub fn open(model_path: &str, input_hw: Option<(usize, usize)>, max_batch: usize, provider: &str) -> Result<Engine, String> {
        let env = ENV.get().ok_or("onnxruntime not initialised")?;
        let (session, provider) = open_session(env, model_path, provider)?;
        let in_shape: Vec<i64> = session.inputs()[0]
            .dtype()
            .tensor_shape()
            .map(|s| s.iter().copied().collect())
            .ok_or("model input is not a tensor")?;
        let out_shape: Vec<i64> = session.outputs()[0]
            .dtype()
            .tensor_shape()
            .map(|s| s.iter().copied().collect())
            .ok_or("model output is not a tensor")?;
        if in_shape.len() != 4 || out_shape.is_empty() {
            return Err(format!("unexpected model shapes {in_shape:?} -> {out_shape:?}"));
        }
        let (in_h, in_w) = match (in_shape[2], in_shape[3], input_hw) {
            (h, w, _) if h > 0 && w > 0 => (h as usize, w as usize),
            (_, _, Some(hw)) => hw,
            _ => return Err(format!("model input {in_shape:?} has a dynamic size; pass one")),
        };
        if let Some((h, w)) = input_hw {
            if (h, w) != (in_h, in_w) {
                return Err(format!("model input is {in_h}x{in_w}, asked for {h}x{w}"));
            }
        }
        // A fixed batch dimension (the stock export) runs one frame at a time;
        // `tools/dynamic_batch.py` makes it dynamic.
        let max_batch = if in_shape[0] < 0 { max_batch.max(1) } else { 1 };
        let in_c = if in_shape[1] > 0 { in_shape[1] as usize } else { 3 };
        let out_per_item: i64 = out_shape[1..].iter().product();
        if out_per_item <= 0 {
            return Err(format!("output shape {out_shape:?} has dynamic dims past the batch"));
        }
        let queue = Arc::new((Mutex::new(Queue { jobs: VecDeque::new(), closed: false }), Condvar::new()));
        let stats = Arc::new(Mutex::new(EngineStats { runs: 0, frames: 0, max_batch_seen: 0, busy_seconds: 0.0 }));
        let (q2, s2) = (queue.clone(), stats.clone());
        let per = out_per_item as usize;
        thread::Builder::new()
            .name("nwframe-infer".into())
            .spawn(move || engine_loop(session, q2, s2, in_c, in_h, in_w, max_batch, per))
            .map_err(|e| e.to_string())?;
        Ok(Engine { queue, stats, size: in_h, in_h, in_w, in_c, max_batch, out_per_item: per, out_shape, provider })
    }

    /// Run several inputs; they ride in one batch when the model allows.
    pub fn infer_many(&self, inputs: Vec<Vec<f32>>) -> Result<Vec<Vec<f32>>, String> {
        let dones: Vec<_> = {
            let (lock, cv) = &*self.queue;
            let mut q = lock.lock().unwrap();
            if q.closed {
                return Err("engine closed".into());
            }
            let d: Vec<_> = inputs
                .into_iter()
                .map(|input| {
                    let done = Arc::new((Mutex::new(None), Condvar::new()));
                    q.jobs.push_back(Job { input, done: done.clone() });
                    done
                })
                .collect();
            cv.notify_one();
            d
        };
        dones
            .into_iter()
            .map(|done| {
                let (lock, cv) = &*done;
                let mut slot = lock.lock().unwrap();
                while slot.is_none() {
                    slot = cv.wait(slot).unwrap();
                }
                slot.take().unwrap()
            })
            .collect()
    }

    /// Run one preprocessed input (3*size*size floats); blocks until done.
    pub fn infer(&self, input: Vec<f32>) -> Result<Vec<f32>, String> {
        let done = Arc::new((Mutex::new(None), Condvar::new()));
        {
            let (lock, cv) = &*self.queue;
            let mut q = lock.lock().unwrap();
            if q.closed {
                return Err("engine closed".into());
            }
            q.jobs.push_back(Job { input, done: done.clone() });
            cv.notify_one();
        }
        let (lock, cv) = &*done;
        let mut slot = lock.lock().unwrap();
        while slot.is_none() {
            slot = cv.wait(slot).unwrap();
        }
        slot.take().unwrap()
    }

    pub fn stats(&self) -> (u64, u64, usize, f64) {
        let s = self.stats.lock().unwrap();
        (s.runs, s.frames, s.max_batch_seen, s.busy_seconds)
    }
}

impl Drop for Engine {
    fn drop(&mut self) {
        let (lock, cv) = &*self.queue;
        lock.lock().unwrap().closed = true;
        cv.notify_all();
    }
}

fn engine_loop(
    mut session: Session,
    queue: Arc<(Mutex<Queue>, Condvar)>,
    stats: Arc<Mutex<EngineStats>>,
    in_c: usize,
    in_h: usize,
    in_w: usize,
    max_batch: usize,
    per: usize,
) {
    let item = in_c * in_h * in_w;
    loop {
        // Take whatever is waiting (up to max_batch): no added latency when
        // one camera asks, natural batches when several asked during the
        // previous run.
        let mut batch: Vec<Job> = {
            let (lock, cv) = &*queue;
            let mut q = lock.lock().unwrap();
            while q.jobs.is_empty() && !q.closed {
                q = cv.wait(q).unwrap();
            }
            if q.jobs.is_empty() && q.closed {
                return;
            }
            let n = q.jobs.len().min(max_batch);
            q.jobs.drain(..n).collect()
        };
        let n = batch.len();
        let started = std::time::Instant::now();
        let result: Result<Vec<f32>, String> = (|| {
            if batch.iter().any(|j| j.input.len() != item) {
                return Err(format!("input must be {item} values ({in_c}x{in_h}x{in_w})"));
            }
            let data: Vec<f32> = if n == 1 {
                std::mem::take(&mut batch[0].input)
            } else {
                let mut d = Vec::with_capacity(n * item);
                for j in &batch {
                    d.extend_from_slice(&j.input);
                }
                d
            };
            let tensor = Tensor::from_array(([n, in_c, in_h, in_w], data)).map_err(|e| e.to_string())?;
            let _one_at_a_time = RUN_LOCK.lock().unwrap_or_else(|e| e.into_inner());
            let outputs = session.run(ort::inputs![tensor]).map_err(|e| e.to_string())?;
            let (_, out) = outputs[0].try_extract_tensor::<f32>().map_err(|e| e.to_string())?;
            if out.len() != n * per {
                return Err(format!("output has {} values, expected {}", out.len(), n * per));
            }
            Ok(out.to_vec())
        })();
        {
            let mut s = stats.lock().unwrap();
            s.runs += 1;
            s.frames += n as u64;
            s.max_batch_seen = s.max_batch_seen.max(n);
            s.busy_seconds += started.elapsed().as_secs_f64();
        }
        let mut result = result;
        for (i, job) in batch.into_iter().enumerate() {
            let r = match &mut result {
                Ok(out) if n == 1 => Ok(std::mem::take(out)),
                Ok(out) => Ok(out[i * per..(i + 1) * per].to_vec()),
                Err(e) => Err(e.clone()),
            };
            let (lock, cv) = &*job.done;
            *lock.lock().unwrap() = Some(r);
            cv.notify_one();
        }
    }
}

// ----------------------------------------------------------------------------
// Decoding
// ----------------------------------------------------------------------------

fn unletterbox(v: f32, pad: usize, scale: f32, limit: usize) -> f32 {
    ((v - pad as f32) / scale).clamp(0.0, limit as f32)
}

/// End-to-end export, `(300, 6)` per frame: rows `[x1, y1, x2, y2, conf, class]`
/// in frame pixels, confidence >= `score`.
pub fn decode_detections(out: &[f32], lb: &Letterbox, w: usize, h: usize, score: f32) -> Vec<[f32; 6]> {
    out.chunks_exact(6)
        .filter(|r| r[4] >= score)
        .map(|r| {
            [
                unletterbox(r[0], lb.pad_x, lb.scale, w),
                unletterbox(r[1], lb.pad_y, lb.scale, h),
                unletterbox(r[2], lb.pad_x, lb.scale, w),
                unletterbox(r[3], lb.pad_y, lb.scale, h),
                r[4],
                r[5],
            ]
        })
        .collect()
}

pub const NUM_KP: usize = 17;
pub const POSE_ROW: usize = 5 + NUM_KP * 3;

fn iou_xywh(a: &[f32; 4], b: &[f32; 4]) -> f32 {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    let inter = (x2 - x1).max(0.0) * (y2 - y1).max(0.0);
    let union = a[2] * a[3] + b[2] * b[3] - inter;
    if union <= 0.0 { 0.0 } else { inter / union }
}

/// Raw pose export, `(56, N)` per frame. Score filter, `cv2.dnn.NMSBoxes`
/// semantics (stable sort by score, greedy IoU), then rows
/// `[x1, y1, x2, y2, conf, (kx, ky, kc) x 17]` in frame pixels.
pub fn decode_poses(out: &[f32], n_anchor: usize, lb: &Letterbox, w: usize, h: usize, score: f32, iou: f32) -> Vec<[f32; POSE_ROW]> {
    let at = |c: usize, i: usize| out[c * n_anchor + i];
    let mut cand: Vec<(usize, f32, [f32; 4])> = (0..n_anchor)
        .filter(|&i| at(4, i) >= score)
        .map(|i| {
            let (cx, cy, bw, bh) = (at(0, i), at(1, i), at(2, i), at(3, i));
            (i, at(4, i), [cx - bw / 2.0, cy - bh / 2.0, bw, bh])
        })
        .collect();
    cand.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(std::cmp::Ordering::Equal));
    let mut kept: Vec<(usize, f32, [f32; 4])> = Vec::new();
    for c in cand {
        if kept.iter().all(|k| iou_xywh(&k.2, &c.2) <= iou) {
            kept.push(c);
        }
    }
    kept.into_iter()
        .map(|(i, conf, b)| {
            let mut row = [0f32; POSE_ROW];
            row[0] = unletterbox(b[0], lb.pad_x, lb.scale, w);
            row[1] = unletterbox(b[1], lb.pad_y, lb.scale, h);
            row[2] = unletterbox(b[0] + b[2], lb.pad_x, lb.scale, w);
            row[3] = unletterbox(b[1] + b[3], lb.pad_y, lb.scale, h);
            row[4] = conf;
            for k in 0..NUM_KP {
                row[5 + k * 3] = unletterbox(at(5 + k * 3, i), lb.pad_x, lb.scale, w);
                row[6 + k * 3] = unletterbox(at(6 + k * 3, i), lb.pad_y, lb.scale, h);
                row[7 + k * 3] = at(7 + k * 3, i);
            }
            row
        })
        .collect()
}

// ----------------------------------------------------------------------------
// Pose heuristics (pose_detector.classify_pose, person_down.is_lying)
// ----------------------------------------------------------------------------

pub const POSE_LABELS: [&str; 6] = ["standing", "bending", "crouching", "sitting", "reaching", "unknown"];
const L_SH: usize = 5;
const R_SH: usize = 6;
const L_WR: usize = 9;
const R_WR: usize = 10;
const L_HIP: usize = 11;
const R_HIP: usize = 12;
const L_KNEE: usize = 13;
const R_KNEE: usize = 14;
const L_ANK: usize = 15;
const R_ANK: usize = 16;

fn kp(k: &[f32], i: usize, min: f32) -> Option<(f64, f64)> {
    if k[i * 3 + 2] < min { None } else { Some((k[i * 3] as f64, k[i * 3 + 1] as f64)) }
}

fn mean_pt(p: &[(f64, f64)]) -> (f64, f64) {
    let n = p.len() as f64;
    (p.iter().map(|q| q.0).sum::<f64>() / n, p.iter().map(|q| q.1).sum::<f64>() / n)
}

fn shoulders_hips(k: &[f32], min: f32) -> Option<(Vec<(f64, f64)>, Vec<(f64, f64)>)> {
    let sh: Vec<_> = [L_SH, R_SH].iter().filter_map(|&i| kp(k, i, min)).collect();
    let hp: Vec<_> = [L_HIP, R_HIP].iter().filter_map(|&i| kp(k, i, min)).collect();
    if sh.is_empty() || hp.is_empty() { None } else { Some((sh, hp)) }
}

/// Torso angle from vertical in degrees (0 upright, 90 horizontal).
pub fn torso_tilt(k: &[f32], min: f32) -> Option<f64> {
    let (sh, hp) = shoulders_hips(k, min)?;
    let (sx, sy) = mean_pt(&sh);
    let (hx, hy) = mean_pt(&hp);
    let (dx, dy) = (hx - sx, hy - sy);
    if dx.abs() < 1e-6 && dy.abs() < 1e-6 {
        return None;
    }
    Some(dx.abs().atan2(dy.abs()).to_degrees())
}

fn angle_deg(a: (f64, f64), b: (f64, f64), c: (f64, f64)) -> Option<f64> {
    let v1 = (a.0 - b.0, a.1 - b.1);
    let v2 = (c.0 - b.0, c.1 - b.1);
    let (n1, n2) = (v1.0.hypot(v1.1), v2.0.hypot(v2.1));
    if n1 < 1e-6 || n2 < 1e-6 {
        return None;
    }
    Some(((v1.0 * v2.0 + v1.1 * v2.1) / (n1 * n2)).clamp(-1.0, 1.0).acos().to_degrees())
}

/// Index into POSE_LABELS; same rule order as pose_detector.classify_pose.
pub fn classify_pose(k: &[f32], min: f32) -> usize {
    if let Some((sh, hp)) = shoulders_hips(k, min) {
        let shoulder_y = mean_pt(&sh).1;
        let mut torso = (mean_pt(&hp).1 - shoulder_y).abs();
        if torso == 0.0 {
            torso = 1.0;
        }
        for wr in [L_WR, R_WR] {
            if let Some(p) = kp(k, wr, min) {
                if shoulder_y - p.1 > 0.05 * torso * 2.0 {
                    return 4;
                }
            }
        }
    }
    if let Some(t) = torso_tilt(k, min) {
        if t > 45.0 {
            return 1;
        }
    }
    let mut best: Option<f64> = None;
    for (hip, knee, ank) in [(L_HIP, L_KNEE, L_ANK), (R_HIP, R_KNEE, R_ANK)] {
        if let (Some(a), Some(b), Some(c)) = (kp(k, hip, min), kp(k, knee, min), kp(k, ank, min)) {
            if let Some(ang) = angle_deg(a, b, c) {
                best = Some(best.map_or(ang, |x: f64| x.max(ang)));
            }
        }
    }
    if let Some(b) = best {
        if b < 120.0 {
            return 2;
        }
        if (70.0..=110.0).contains(&b) {
            return 3;
        }
        if b > 160.0 {
            return 0;
        }
    }
    5
}

/// person_down.is_lying on an integer box.
pub fn is_lying(x1: i64, y1: i64, x2: i64, y2: i64, k: &[f32], min: f32) -> bool {
    let (w, h) = (x2 - x1, y2 - y1);
    if w <= 0 || h <= 0 {
        return false;
    }
    let aspect = w as f64 / h as f64;
    match torso_tilt(k, min) {
        None => aspect >= 1.8,
        Some(t) => aspect >= 1.3 && t >= 60.0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn letterbox_720p() {
        let lb = letterbox_params(1280, 720, 640);
        assert_eq!((lb.new_w, lb.new_h, lb.pad_x, lb.pad_y), (640, 360, 0, 140));
        let bgr = vec![10u8, 20, 30].repeat(1280 * 720);
        let mut out = vec![0f32; 3 * 640 * 640];
        preprocess(&bgr, 1280, 720, 640, &mut out);
        let p = 640 * 640;
        // Padding rows are 114, the image is RGB = (30, 20, 10).
        assert!((out[0] - 114.0 / 255.0).abs() < 1e-6);
        let mid = 320 * 640 + 320;
        assert!((out[mid] - 30.0 / 255.0).abs() < 1e-6);
        assert!((out[p + mid] - 20.0 / 255.0).abs() < 1e-6);
        assert!((out[2 * p + mid] - 10.0 / 255.0).abs() < 1e-6);
    }

    #[test]
    fn nms_keeps_best_of_overlap() {
        let n = 3;
        let mut out = vec![0f32; POSE_ROW * n];
        let boxes = [(100.0, 100.0, 50.0, 100.0, 0.9), (102.0, 101.0, 50.0, 100.0, 0.8), (400.0, 300.0, 40.0, 80.0, 0.5)];
        for (i, b) in boxes.iter().enumerate() {
            out[i] = b.0;
            out[n + i] = b.1;
            out[2 * n + i] = b.2;
            out[3 * n + i] = b.3;
            out[4 * n + i] = b.4;
        }
        let lb = Letterbox { scale: 1.0, pad_x: 0, pad_y: 0, new_w: 640, new_h: 640 };
        let rows = decode_poses(&out, n, &lb, 640, 640, 0.25, 0.45);
        assert_eq!(rows.len(), 2);
        assert!((rows[0][4] - 0.9).abs() < 1e-6 && (rows[1][4] - 0.5).abs() < 1e-6);
        assert!((rows[0][0] - 75.0).abs() < 1e-4 && (rows[0][3] - 150.0).abs() < 1e-4);
    }

    #[test]
    fn pose_rules() {
        let mut k = vec![0f32; NUM_KP * 3];
        let set = |k: &mut Vec<f32>, i: usize, x: f32, y: f32| {
            k[i * 3] = x;
            k[i * 3 + 1] = y;
            k[i * 3 + 2] = 0.9;
        };
        // Upright with straight legs.
        set(&mut k, L_SH, 100.0, 100.0);
        set(&mut k, R_SH, 120.0, 100.0);
        set(&mut k, L_HIP, 102.0, 200.0);
        set(&mut k, R_HIP, 118.0, 200.0);
        set(&mut k, L_KNEE, 102.0, 260.0);
        set(&mut k, L_ANK, 102.0, 320.0);
        assert_eq!(POSE_LABELS[classify_pose(&k, 0.3)], "standing");
        assert!(!is_lying(90, 90, 130, 330, &k, 0.3));
        // Wrist above the shoulders.
        set(&mut k, L_WR, 100.0, 50.0);
        assert_eq!(POSE_LABELS[classify_pose(&k, 0.3)], "reaching");
        // Lying: horizontal torso, wide box.
        let mut l = vec![0f32; NUM_KP * 3];
        set(&mut l, L_SH, 100.0, 300.0);
        set(&mut l, L_HIP, 200.0, 305.0);
        assert!(is_lying(80, 280, 320, 330, &l, 0.3));
    }
}
