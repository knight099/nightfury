from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Backend API
    backend_url: str = "https://nightfury-backend.vercel.app"
    worker_api_key: str = "change-me-worker-secret"
    device_token: str = Field(default="", validation_alias="NIGHTWATCH_DEVICE_TOKEN")

    # GCS
    gcs_bucket: str = "nightwatch-events"
    gcs_project: str = "nightwatch-dev"

    # Gemini
    gemini_model: str = "gemini-2.5-flash"
    gemini_max_concurrent: int = 5
    gemini_timeout_seconds: int = 10
    # Cost guard: at most one Gemini call per camera per this many seconds,
    # and at most this many per camera per day. YOLO decides everything else.
    gemini_min_interval_seconds: float = 30.0
    gemini_daily_cap_per_camera: int = 200
    gemini_vertex_project: str = "gebra-ai"
    gemini_vertex_location: str = "us-central1"
    gemini_api_key: str = ""

    # Vision provider order for escalated frames: comma-separated, tried in
    # order, the next one only when the previous could not answer (error,
    # timeout, circuit open — never merely "no events"). Values: gemini, openai.
    vision_providers: str = "gemini,openai"
    # OpenAI (ChatGPT) vision. On an edge box (device token present) calls go
    # through the backend's /api/edge/vision/openai and these are ignored:
    # no static OpenAI key on customer hardware. Worker-VM mode only.
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_vision_model: str = "gpt-4.1-mini"
    openai_timeout_seconds: int = 20

    # Stream
    ffmpeg_path: str = "ffmpeg"
    frame_width: int = 1280
    frame_height: int = 720
    max_decode_fps: int = 10
    hw_decode: str = "auto"  # auto | off | vaapi | qsv | cuda | v4l2m2m | videotoolbox | d3d11va (hw_decode.py)
    # Decode the NVR's low-res sub-stream for detection when its URL can be
    # derived from the main-stream URL (falls back to main automatically).
    use_substream: bool = True
    ring_buffer_seconds: int = 30
    # Per-frame loop: "auto" (Rust nwframe when installed), "rust", "python".
    # See frame_source.py.
    frame_loop: str = "auto"
    rust_stages: str = "auto"  # nwframe for YOLO/pose, tracking, encoding, re-ID: auto | off
    yolo_max_batch: int = 8  # frames per inference across cameras (needs a dynamic-batch model)
    yolo_intra_threads: int = 0  # threads in the pool every Rust-run model shares; 0 = one per core
    # Where the Rust engine runs models: cpu | auto | cuda | openvino | coreml |
    # directml | xnnpack. Needs an onnxruntime build that has the provider
    # (onnxruntime-gpu, onnxruntime-openvino, ...); falls back to CPU otherwise.
    inference_provider: str = "cpu"
    # fp32 | int8: int8 loads <model>.int8.onnx (tools/quantize_int8.py) when
    # it exists. Slower than fp32 on x86; measure on the board first.
    yolo_precision: str = "fp32"
    clip_format: str = "yuv420p"  # Rust loop's clip buffer: yuv420p or jpeg
    clip_jpeg_quality: int = 85

    # Motion detection
    motion_threshold: float = 0.01
    motion_pixel_threshold: int = 25

    # Sampling
    idle_fps: float = 1.0
    active_fps: float = 5.0
    no_motion_timeout: float = 10.0

    # YOLO local detection (gates + short-circuits Gemini calls)
    yolo_enabled: bool = True
    yolo_model_path: str = "models/yolo26n.onnx"
    yolo_input_size: int = 640
    yolo_fastpath_confidence: float = 0.75
    yolo_escalate_floor: float = 0.35

    # Pose detection + step-sequence tracking
    pose_enabled: bool = True
    pose_model_path: str = "models/yolo26n-pose.onnx"
    pose_input_size: int = 640
    pose_keypoint_confidence: float = 0.3
    track_iou_threshold: float = 0.3
    track_ttl_seconds: float = 5.0
    # Possible person down (person_down.py, unvalidated heuristic)
    person_down_seconds: float = 10.0
    person_down_min_samples: int = 3

    # Worker
    worker_id: str = "worker-local"
    max_cameras: int = 12
    health_report_interval: int = 30
    assignment_poll_interval: int = 10

    # Latest-frame uploader (for live-ish snapshot polling from frontend)
    latest_frame_interval_seconds: float = 2.0
    latest_frame_quality: int = 70

    # Persist-first event outbox: every event is written here before any
    # upload or POST and stays until the backend has it. Lives under the
    # agent's state dir (NIGHTWATCH_STATE_DIR, passed by the Go agent), not
    # /tmp, so a reboot does not lose an outage's worth of events.
    nightwatch_state_dir: str = "./state"
    outbox_path: str = ""  # default: <nightwatch_state_dir>/outbox
    outbox_max_rows: int = 10000
    outbox_max_bytes: int = 2 * 1024**3
    outbox_drain_interval_seconds: float = 10.0
    # The pre-outbox payload-only queue; its rows are imported once on start.
    legacy_offline_queue_path: str = "/tmp/nightwatch_worker_queue.sqlite3"

    @property
    def outbox_dir(self) -> str:
        import os

        return self.outbox_path or os.path.join(self.nightwatch_state_dir, "outbox")



config = Config()
