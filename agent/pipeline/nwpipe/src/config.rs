//! Settings from the environment, with the same names and defaults as the
//! Python pipeline's `config.py` (env names are the field names upper-cased).

use std::env;
use std::path::PathBuf;

#[derive(Clone, Debug)]
pub struct Config {
    pub backend_url: String,
    pub worker_api_key: String,
    pub device_token: String,

    pub gemini_model: String,
    pub gemini_max_concurrent: usize,
    pub gemini_timeout_seconds: f64,
    pub gemini_min_interval_seconds: f64,
    pub gemini_daily_cap_per_camera: u32,
    pub gemini_vertex_project: String,
    pub gemini_vertex_location: String,
    pub gemini_api_key: String,

    pub vision_providers: String,
    pub openai_api_key: String,
    pub openai_base_url: String,
    pub openai_vision_model: String,
    pub openai_timeout_seconds: f64,

    pub ffmpeg_path: String,
    pub frame_width: usize,
    pub frame_height: usize,
    pub max_decode_fps: u32,
    pub hw_decode: String,
    pub use_substream: bool,
    pub yolo_max_batch: usize,
    pub yolo_intra_threads: usize,
    pub inference_provider: String,
    pub yolo_precision: String,
    pub clip_format: String,
    pub clip_jpeg_quality: u8,

    pub motion_threshold: f64,
    pub motion_pixel_threshold: u8,
    pub idle_fps: f64,
    pub active_fps: f64,
    pub no_motion_timeout: f64,

    pub yolo_enabled: bool,
    pub yolo_model_path: String,
    pub yolo_input_size: usize,
    pub yolo_fastpath_confidence: f64,
    pub yolo_escalate_floor: f64,

    pub pose_enabled: bool,
    pub pose_model_path: String,
    pub pose_input_size: usize,
    pub pose_keypoint_confidence: f32,
    pub track_iou_threshold: f64,
    pub track_ttl_seconds: f64,
    pub person_down_seconds: f64,
    pub person_down_min_samples: u32,

    pub worker_id: String,
    pub max_cameras: usize,
    pub health_report_interval: f64,
    pub assignment_poll_interval: f64,

    pub latest_frame_interval_seconds: f64,
    pub latest_frame_quality: f32,

    pub nightwatch_state_dir: String,
    pub outbox_path: String,
    pub outbox_max_rows: i64,
    pub outbox_max_bytes: i64,
    pub outbox_drain_interval_seconds: f64,
    pub legacy_offline_queue_path: String,

    pub reid_model_path: String,
    pub cameras_config: String,
    pub ort_dylib_path: String,
    // Task agents: escalation broker
    pub verify_per_minute: f64,
    pub verify_cache_seconds: f64,
    // Task agents: on-demand skills (each off when its model path is empty)
    pub plate_detect_model_path: String,
    pub plate_ocr_model_path: String,
    pub plate_ocr_alphabet: String,
    pub plate_ocr_pad: String,
    pub open_vocab_model_path: String,
    pub open_vocab_classes: String,
    pub scene_model_path: String,
    pub scene_prompts_path: String,
    // Segment recorder (on the box only; see recorder.rs)
    pub segment_recorder: String,
    pub segment_seconds: u64,
    pub segment_keep_minutes: f64,
    pub segment_max_mb: u64,
    // Clock (clock.rs)
    pub ptp_device: String,
    // Audio (audio.rs) and sensors (sensors.rs)
    pub audio_sources: String,
    pub audio_model_path: String,
    pub audio_classes: String,
    pub audio_min_score: f32,
    pub sensors: String,
    pub rtsp_client: String,
}

fn get(name: &str) -> Option<String> {
    env::var(name).ok().or_else(|| env::var(name.to_lowercase()).ok())
}

fn s(name: &str, default: &str) -> String {
    get(name).unwrap_or_else(|| default.to_string())
}

fn n<T: std::str::FromStr>(name: &str, default: T) -> T {
    get(name).and_then(|v| v.trim().parse().ok()).unwrap_or(default)
}

fn b(name: &str, default: bool) -> bool {
    match get(name).map(|v| v.trim().to_lowercase()) {
        Some(v) if ["1", "true", "yes", "on", "y", "t"].contains(&v.as_str()) => true,
        Some(v) if ["0", "false", "no", "off", "n", "f"].contains(&v.as_str()) => false,
        _ => default,
    }
}

impl Config {
    pub fn from_env() -> Config {
        Config {
            backend_url: get("BACKEND_URL").or_else(|| get("NIGHTWATCH_BACKEND_URL")).unwrap_or_else(|| "https://nightfury-backend.vercel.app".into()),
            worker_api_key: s("WORKER_API_KEY", "change-me-worker-secret"),
            device_token: s("NIGHTWATCH_DEVICE_TOKEN", ""),

            verify_per_minute: n("VERIFY_PER_MINUTE", 6.0),
            verify_cache_seconds: n("VERIFY_CACHE_SECONDS", 120.0),
            plate_detect_model_path: s("PLATE_DETECT_MODEL_PATH", ""),
            plate_ocr_model_path: s("PLATE_OCR_MODEL_PATH", ""),
            plate_ocr_alphabet: s("PLATE_OCR_ALPHABET", "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_"),
            plate_ocr_pad: s("PLATE_OCR_PAD", "_"),
            open_vocab_model_path: s("OPEN_VOCAB_MODEL_PATH", ""),
            open_vocab_classes: s("OPEN_VOCAB_CLASSES", ""),
            scene_model_path: s("SCENE_MODEL_PATH", ""),
            scene_prompts_path: s("SCENE_PROMPTS_PATH", ""),
            segment_recorder: s("SEGMENT_RECORDER", "demand"),
            segment_seconds: n("SEGMENT_SECONDS", 10),
            segment_keep_minutes: n("SEGMENT_KEEP_MINUTES", 10.0),
            segment_max_mb: n("SEGMENT_MAX_MB", 512),
            ptp_device: s("PTP_DEVICE", ""),
            audio_sources: s("AUDIO_SOURCES", ""),
            audio_model_path: s("AUDIO_MODEL_PATH", ""),
            audio_classes: s("AUDIO_CLASSES", ""),
            audio_min_score: n("AUDIO_MIN_SCORE", 0.3),
            sensors: s("SENSORS", ""),
            rtsp_client: s("RTSP_CLIENT", "ffmpeg"),
            gemini_model: s("GEMINI_MODEL", "gemini-2.5-flash"),
            gemini_max_concurrent: n("GEMINI_MAX_CONCURRENT", 5),
            gemini_timeout_seconds: n("GEMINI_TIMEOUT_SECONDS", 10.0),
            gemini_min_interval_seconds: n("GEMINI_MIN_INTERVAL_SECONDS", 30.0),
            gemini_daily_cap_per_camera: n("GEMINI_DAILY_CAP_PER_CAMERA", 200),
            gemini_vertex_project: s("GEMINI_VERTEX_PROJECT", "gebra-ai"),
            gemini_vertex_location: s("GEMINI_VERTEX_LOCATION", "us-central1"),
            gemini_api_key: s("GEMINI_API_KEY", ""),

            vision_providers: s("VISION_PROVIDERS", "gemini,openai"),
            openai_api_key: s("OPENAI_API_KEY", ""),
            openai_base_url: s("OPENAI_BASE_URL", "https://api.openai.com/v1"),
            openai_vision_model: s("OPENAI_VISION_MODEL", "gpt-4.1-mini"),
            openai_timeout_seconds: n("OPENAI_TIMEOUT_SECONDS", 20.0),

            ffmpeg_path: s("FFMPEG_PATH", "ffmpeg"),
            frame_width: n("FRAME_WIDTH", 1280),
            frame_height: n("FRAME_HEIGHT", 720),
            max_decode_fps: n("MAX_DECODE_FPS", 10),
            hw_decode: s("HW_DECODE", "auto"),
            use_substream: b("USE_SUBSTREAM", true),
            yolo_max_batch: n("YOLO_MAX_BATCH", 8),
            yolo_intra_threads: n("YOLO_INTRA_THREADS", 0),
            inference_provider: s("INFERENCE_PROVIDER", "cpu"),
            yolo_precision: s("YOLO_PRECISION", "fp32"),
            clip_format: s("CLIP_FORMAT", "yuv420p"),
            clip_jpeg_quality: n("CLIP_JPEG_QUALITY", 85),

            motion_threshold: n("MOTION_THRESHOLD", 0.01),
            motion_pixel_threshold: n("MOTION_PIXEL_THRESHOLD", 25),
            idle_fps: n("IDLE_FPS", 1.0),
            active_fps: n("ACTIVE_FPS", 5.0),
            no_motion_timeout: n("NO_MOTION_TIMEOUT", 10.0),

            yolo_enabled: b("YOLO_ENABLED", true),
            yolo_model_path: s("YOLO_MODEL_PATH", "models/yolo26n.onnx"),
            yolo_input_size: n("YOLO_INPUT_SIZE", 640),
            yolo_fastpath_confidence: n("YOLO_FASTPATH_CONFIDENCE", 0.75),
            yolo_escalate_floor: n("YOLO_ESCALATE_FLOOR", 0.35),

            pose_enabled: b("POSE_ENABLED", true),
            pose_model_path: s("POSE_MODEL_PATH", "models/yolo26n-pose.onnx"),
            pose_input_size: n("POSE_INPUT_SIZE", 640),
            pose_keypoint_confidence: n("POSE_KEYPOINT_CONFIDENCE", 0.3),
            track_iou_threshold: n("TRACK_IOU_THRESHOLD", 0.3),
            track_ttl_seconds: n("TRACK_TTL_SECONDS", 5.0),
            person_down_seconds: n("PERSON_DOWN_SECONDS", 10.0),
            person_down_min_samples: n("PERSON_DOWN_MIN_SAMPLES", 3),

            worker_id: s("WORKER_ID", "worker-local"),
            max_cameras: n("MAX_CAMERAS", 12),
            health_report_interval: n("HEALTH_REPORT_INTERVAL", 30.0),
            assignment_poll_interval: n("ASSIGNMENT_POLL_INTERVAL", 10.0),

            latest_frame_interval_seconds: n("LATEST_FRAME_INTERVAL_SECONDS", 2.0),
            latest_frame_quality: n("LATEST_FRAME_QUALITY", 70.0),

            nightwatch_state_dir: s("NIGHTWATCH_STATE_DIR", "./state"),
            outbox_path: s("OUTBOX_PATH", ""),
            outbox_max_rows: n("OUTBOX_MAX_ROWS", 10000),
            outbox_max_bytes: n("OUTBOX_MAX_BYTES", 2 * 1024 * 1024 * 1024),
            outbox_drain_interval_seconds: n("OUTBOX_DRAIN_INTERVAL_SECONDS", 10.0),
            legacy_offline_queue_path: s("LEGACY_OFFLINE_QUEUE_PATH", "/tmp/nightwatch_worker_queue.sqlite3"),

            reid_model_path: s("REID_MODEL_PATH", ""),
            cameras_config: s("CAMERAS_CONFIG", "cameras.json"),
            ort_dylib_path: s("ORT_DYLIB_PATH", ""),
        }
    }

    pub fn outbox_dir(&self) -> PathBuf {
        if self.outbox_path.is_empty() {
            PathBuf::from(&self.nightwatch_state_dir).join("outbox")
        } else {
            PathBuf::from(&self.outbox_path)
        }
    }

    /// `path`, or its `.int8.onnx` sibling when YOLO_PRECISION=int8 and it exists.
    pub fn model_file(&self, path: &str) -> String {
        if self.yolo_precision.eq_ignore_ascii_case("int8") {
            let q = match path.strip_suffix(".onnx") {
                Some(stem) => format!("{stem}.int8.onnx"),
                None => format!("{path}.int8"),
            };
            if std::path::Path::new(&q).exists() {
                return q;
            }
            log::warn!("YOLO_PRECISION=int8 but {q} does not exist; using {path}");
        }
        path.to_string()
    }
}
