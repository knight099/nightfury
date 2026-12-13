# Nightwatch Worker — Development Rules

## What's Already Built (Current State)

### Completed
- **Full project scaffold:** Dockerfile (Python 3.11 + FFmpeg), requirements.txt, .env.example, cameras.json.example
- **Stream ingest (stream_ingest.py):** FFmpeg subprocess management, RTSP pull + RTMP push support, auto-reconnect with exponential backoff (5 attempts), raw BGR24 frame output at 720p
- **Ring buffer (ring_buffer.py):** Circular deque holding 30s of timestamped frames, window extraction for clip cutting
- **Motion detector (motion_detector.py):** Frame differencing (grayscale + blur + absdiff + threshold), 1% pixel change threshold, <1ms per frame
- **Frame sampler (frame_sampler.py):** Adaptive state machine (IDLE 1fps / ACTIVE 5fps), 10s no-motion timeout, frame deduplication via correlation check (>98% similar = skip)
- **Vision providers (vision_router.py):** `VISION_PROVIDERS` (default `gemini,openai`) orders Gemini and OpenAI; the next is tried only when the previous could not answer (error, timeout, open breaker), never on "no events". `openai_client.py`: on an edge box it posts frames to the backend's `/api/edge/vision/openai` (key stays on backend); without a device token it calls OpenAI directly with `OPENAI_API_KEY`. Both share `gemini_client.parse_events` and set `DetectedEvent.ai_model`.
- **Gemini client (gemini_client.py):** google-genai SDK async calls, gemini-2.0-flash model, structured JSON response, circuit breaker (10 failures → 30s pause), semaphore concurrency limit, confidence filtering per sensitivity level
- **Prompt builder (prompt_builder.py):** Camera-config-driven prompt generation with enabled events, detection zones, sensitivity, timestamp/timezone
- **Event packager (event_packager.py):** OpenCV bounding box annotation (#1E90FF blue), WebP snapshot encoding (quality 85), 10s H.264 clip cutting via FFmpeg subprocess (CRF 28), GCS upload, POST to backend API
- **GCS uploader (gcs_uploader.py):** google-cloud-storage SDK, async upload to configurable bucket
- **API client (api_client.py):** httpx async client, posts events to `/internal/events`, sends heartbeats to `/internal/heartbeat`, X-Worker-Key auth
- **Camera worker (camera_worker.py):** Full pipeline orchestration per camera (ingest → buffer → motion → sample → AI → package), stats tracking, heartbeat reporting, error recovery
- **Supervisor (supervisor.py):** Manages multiple camera workers, loads config from cameras.json, health checks every 30s, auto-restarts dead workers, Gemini stats logging
- **Latest-frame periodic uploader:** encode current frame as WebP q70 every 2s and upload to GCS at `latest/{camera_id}.webp` for live-view polling.
- **Main entry (main.py):** asyncio runner, SIGTERM/SIGINT graceful shutdown
- **Unit tests:** `tests/` (run `python -m pytest -q`; also run in CI)

### Not Yet Built (Planned)
- Model hot-swap / OTA update capability
- Integration tests with real RTSP streams
- Monitoring / metrics export (Prometheus)
- Multi-process mode (currently single-process with async tasks per camera)

## Identity
- **Service:** Stream Processing Worker
- **Language:** Python 3.11+
- **Key Deps:** FFmpeg (subprocess), OpenCV, google-genai SDK, httpx
- **Deployment:** GCE VMs or any Linux machine with FFmpeg installed

## Architecture Rules

### Pipeline Design
- Each camera gets its own `CameraWorker` instance (isolated processing)
- Pipeline stages are sequential per camera: Ingest → Buffer → Motion → Sample → AI → Package → Upload
- `WorkerSupervisor` manages all camera workers on a single machine
- Workers are async (asyncio) — FFmpeg frame reads are offloaded with `asyncio.to_thread`
- Never block the event loop — all I/O is async or threaded

### Stream Handling
- RTSP pulled via FFmpeg subprocess piping raw frames to stdout
- RTMP push mode: read from local nginx-rtmp as if it were RTSP
- Decode to exactly 720p BGR24 — NEVER send full-res to Gemini (waste of tokens)
- Ring buffer holds last 30 seconds of frames (for clip extraction)
- Ring buffer stores raw numpy arrays in a `deque(maxlen=N)` — simple and fast
- Auto-reconnect on stream drop: 5 attempts with exponential backoff (5s, 10s, 15s, 20s, 25s)
- After max reconnects → mark camera "error" via heartbeat, stop trying

### Rust stages (`nwframe/`, Python kept as fallback)
- `FRAME_LOOP` = `auto` (Rust when `nwframe` is installed) | `rust` | `python` (`frame_source.py`). Both loops read every decoded frame, keep the clip window, gate on motion and sample; YOLO and everything after see only sampled frames. Each source waits on its own thread (`_reader`), not on asyncio's shared executor
- `RUST_STAGES` = `auto` | `off` (`nwaccel.py`) covers the per-sample stages:
  - `yolo_detector.YoloDetector` / `pose_detector.PoseDetector` use `nwframe.Detector`: one engine per model, one shared onnxruntime thread pool, one run at a time, requests batched across cameras (`YOLO_MAX_BATCH`), no busy-wait spinning (`NWFRAME_ORT_SPIN=1` to allow it). `.backend` says which path runs
  - `person_tracker` / `footfall` use `nwframe.Tracker` (ByteTrack + smoother) and `nwframe.LineCounter`. Zone checks use `nwframe.PolygonZone` / `nwframe.point_in_polygon`. Pose labels and `lying` come from the engine
  - Snapshots (`event_packager._snapshot`) and the live frame / vision JPEG (`camera_worker`) use `nwframe.annotate_webp` / `encode_webp` / `encode_jpeg`
  - `reid.stripes_vector` uses `nwframe.stripes_vector` (`stripes_vector_py` is the Python one)
- The models are batch-dynamic (`tools/dynamic_batch.py`; needs `pip install onnx`). Re-run it after re-exporting a model, or the engine runs one frame at a time
- Build: `pip install maturin && pip install ./nwframe` (or `maturin develop --release` inside `nwframe/`); tests: `cargo test --release` and `tests/test_rust_stages.py`
- Rust clip ring: last 6 s as YUV 4:2:0 (`CLIP_FORMAT=yuv420p`) or JPEG (`CLIP_FORMAT=jpeg`, `CLIP_JPEG_QUALITY`). The Python ring holds `RING_BUFFER_SECONDS` of raw frames, ~800 MB a camera at 720p/10 fps
- `INFERENCE_PROVIDER` (cpu | auto | cuda | openvino | coreml | directml | xnnpack, CPU fallback), `YOLO_PRECISION=int8` (`tools/quantize_int8.py` makes `<model>.int8.onnx`; slower on x86), `REID_MODEL_PATH` runs on `nwframe.Embedder`, `HW_DECODE` (`hw_decode.py`)
- `nwagent/`: task agents. `task_agents.py` wraps `nwagent.Host` (the same host nwpipe links): plans from assignments `agents`, one frame observation per YOLO-analysed sample (pose tracks matched onto person boxes), a 1 s tick in the supervisor for time rules, events with `metadata_extra`, per-agent state in the heartbeat. Without the wheel every placed plan is reported as an error. Demand (`TaskAgents.demand`) decides which skills run per camera and raises sampling rates; `edge_skills.py` (plate / open-vocab / scene via nwframe), `escalation_broker.py` (verify questions), `segment_recorder.py` (rolling on-box segments for long `record` windows; the only stored video, bounded, never uploaded) mirror nwpipe's `skills.rs`, `broker.rs`, `recorder.rs`. `edge_inputs.py` mirrors nwpipe's `audio.rs` / `sensors.rs` (audio sources and sensors started only while an agent reads them; audio analysed, never recorded). Tests: `cargo test --release` in `nwagent/`, `tests/test_task_agents.py`, `tests/test_agent_skills.py`, `tests/test_edge_inputs.py`
- `nwpipe/`: this whole pipeline as one Rust binary (no Python), same env vars, backend calls and outbox files. `cargo test --release` / `cargo build --release` inside `nwpipe/`; install as `bin/nwpipe` and the Go agent runs it (`AGENT_PIPELINE=auto|rust|python`). Behaviour changes here must be made in both
- Measure:
  - `python -m tools.rust_parity <videos>`: Rust vs Python outputs and timings
  - `python -m tools.frame_loop_bench agreement <videos>`: motion agreement
  - `python -m tools.frame_loop_bench stress <video> --cameras 1 8 16 [--yolo | --full]`

### Motion Detection
- Gate ALL Gemini calls behind motion detection — no motion = no API call = no cost
- Use simple frame differencing (grayscale + blur + absdiff + threshold)
- Threshold: 1% of pixels changed = motion detected
- Cost: <1ms per frame — negligible
- This is the #1 cost-saving measure — without it, Gemini bills explode

### YOLO Local Detection Gate
- After motion + frame sampling, a local YOLO26n ONNX model (`yolo_detector.py`, CPU-only via onnxruntime) runs before any Gemini call
- No relevant object (mapped from `enabled_events`) in frame → drop, no Gemini call at all
- High-confidence person/vehicle/animal/intrusion (>= `YOLO_FASTPATH_CONFIDENCE`, default 0.75) → event emitted directly from YOLO, no Gemini call
- Mid-confidence (between `YOLO_ESCALATE_FLOOR` and fastpath threshold) or any other enabled event type (loitering, custom types) → escalates to Gemini exactly as before
- Model file lives at `models/yolo26n.onnx` (path configurable via `YOLO_MODEL_PATH`); if missing or fails to load, `YoloDetector.available` is `False` and every frame escalates to Gemini — fail-soft, never crashes the worker
- Exported **end-to-end (`end2end=True`, the export default)**: the ONNX graph does its own NMS and returns a fixed `(1, 300, 6)` tensor of `[x1, y1, x2, y2, confidence, class_id]` in pixel coords relative to the letterboxed 640 input — `_postprocess` just confidence-filters and undoes the letterbox, no `cv2.dnn.NMSBoxes` pass
- To (re)generate the model: `pip install ultralytics && python3 -c "from ultralytics import YOLO; YOLO('yolo26n.pt').export(format='onnx', end2end=True)"`, then move the resulting `yolo26n.onnx` into `models/`

### Pose-Based Step-Sequence Tracking
- For cameras with a non-empty `step_sequence` configured, a local YOLO26n-pose ONNX model (`pose_detector.py`, CPU-only via onnxruntime) runs after the YOLO gate stage, independent of its drop/emit/escalate decision
- Detected people are tracked frame-to-frame with `ByteTrack` (vendored from `roboflow/supervision`, see "Vendored Tracking & Zone Code" below), wrapped by `person_tracker.py::PersonTracker`. Still no re-identification — a track lost past ByteTrack's own `lost_track_buffer` window starts a fresh sequence on reappearance — but ByteTrack's Kalman-filter prediction survives brief single-frame misses that the old greedy-IoU matcher didn't
- Each tracked person's (zone, pose label) is checked against the camera's ordered `step_sequence` by `sequence_engine.py`; skipping ahead, stalling past a step's `max_seconds`, or completing all steps emits a `step_skipped` / `step_timeout` / `sequence_completed` event directly — no Gemini call
- Pose labels are geometric heuristics on 17 COCO keypoints: `standing`, `bending`, `crouching`, `sitting`, `reaching`, `unknown` (see `classify_pose` in `pose_detector.py`)
- Model file lives at `models/yolo26n-pose.onnx` (path configurable via `POSE_MODEL_PATH`); if missing or fails to load, `PoseDetector.available` is `False` and the stage is skipped entirely — fail-soft, never crashes the worker
- Exported **raw, non-end-to-end (`end2end=False`)** — deliberately, unlike the detection model above: Ultralytics' end-to-end/NMS-free export output layout for the pose task isn't documented, so `_postprocess`'s existing `(1, 56, N)` (4 bbox + 1 conf + 17*3 keypoints) parsing + `cv2.dnn.NMSBoxes` path is kept as-is pending verification against a real export
- To (re)generate the model: `pip install ultralytics && python3 -c "from ultralytics import YOLO; YOLO('yolo26n-pose.pt').export(format='onnx', end2end=False)"`, then move the resulting `yolo26n-pose.onnx` into `models/`. **Before deploying, inspect the exported model's actual output shape** (e.g. via `onnx.load(...).graph.output` or a Netron view) to confirm it still matches the `(1, 56, N)` layout `_postprocess` assumes — YOLO26's DFL-free box regression may have changed the raw head's channel layout

### Footfall & Zone Tracking
- `footfall.py::FootfallCounter` runs its own, independent `ByteTrack` instance (does not share track ids with the pose-tracking one above — they consume detections from two different models: the pose model vs. the general YOLO gate's person boxes) plus one `LineZone` per configured counting line, both vendored from `roboflow/supervision`
- `yolo_detector.py::_zone_containing` (intrusion-zone membership) runs on a cached `PolygonZone` per configured zone shape, replacing a hand-rolled ray-casting test. Explicitly overrides `triggering_anchors=(Position.CENTER,)` to match the prior box-center convention — `PolygonZone`'s upstream default is `BOTTOM_CENTER`, which would silently change which detections trigger an intrusion alert
- Both `PersonTracker` and `FootfallCounter` run their tracked boxes through a private `DetectionsSmoother` (3-frame moving average) before anything downstream reads them, damping single-frame bbox jitter
- This code is **vendored source, not a `supervision` pip dependency** — see "Vendored Tracking & Zone Code" below

### Vendored Tracking & Zone Code
- `sv_vendor/` holds trimmed source from `roboflow/supervision` (`Detections`, `ByteTrack`, `LineZone`, `PolygonZone`, `DetectionsSmoother`) — vendored rather than `pip install supervision` because that package declares `opencv-python` and `matplotlib` as hard dependencies, which conflict with / bloat the `opencv-python-headless` this ARM edge box needs. The vendor's real dependency list is `numpy` + `scipy` + the already-pinned `opencv-python-headless` — nothing else
- `sv_vendor/VENDORED_FROM.md` records the exact upstream commit SHA and file/line range each module was vendored from
- Design + rationale: `docs/superpowers/plans/2026-08-21-supervision-tracking-refactor.md`

### Frame Sampling
- Two states: IDLE (1 fps to AI) and ACTIVE (5 fps to AI)
- Transition: motion detected → ACTIVE; no motion for 10s → IDLE
- Deduplication: skip if frame >98% similar to last sampled (SSIM/correlation check)
- Never exceed `gemini_max_concurrent` simultaneous API calls (semaphore-controlled)
- Max budget: 5 calls/second/camera (configurable)

### Gemini Vision API (OpenAI follows the same JSON contract, circuit breaker and confidence filtering)
- Model: `gemini-2.0-flash` (fast, cheap, vision-native)
- Auth: Vertex AI via Application Default Credentials (`gcloud auth application-default login`) is the primary path
- Fallback: if Vertex client init fails OR a call returns an auth error (401/403/credential), and `GEMINI_API_KEY` is set, the client transparently switches to `genai.Client(api_key=...)` (AI Studio endpoint) and retries once. If no key is set, behavior is unchanged.
- ALWAYS request `response_mime_type="application/json"` for structured output
- Temperature: 0.1 (near-deterministic for consistent detections)
- Timeout: 10 seconds per call — skip frame on timeout, don't retry
- Circuit breaker: >10 failures in 60s → pause all Gemini calls for 30s
- Parse response as JSON — if malformed, log and skip (don't crash)
- Filter events by camera's `enabled_events` list AND `sensitivity` threshold:
  - low: confidence > 0.85
  - medium: confidence > 0.70
  - high: confidence > 0.50

### Event Packaging
- Annotate snapshot with bounding boxes (OpenCV, blue color #1E90FF)
- Encode snapshot as WebP quality 85 (~50-100KB)
- Cut 10s clip from ring buffer (5s before + 5s after event)
- Encode clip as H.264 MP4 via FFmpeg subprocess (CRF 28, fast preset)
- Persist first: the event, snapshot and clip go into the disk outbox (`event_outbox.py`) before any upload or POST
- Then upload snapshot → upload clip → POST `/internal/events` with `client_event_id`, each step's result stored; failures back off and the supervisor's drain loop retries (backend dedupes on `client_event_id`)
- Outbox is bounded (`OUTBOX_MAX_BYTES`, `OUTBOX_MAX_ROWS`); oldest clips are shed first, then oldest events; backlog reported in the heartbeat as `event_backlog`

### Live snapshot upload
- Each camera worker uploads its latest decoded frame as WebP q70 to GCS `latest/{camera_id}.webp` every 2s
- Skip upload if frame unchanged since last iteration
- Fail-soft: GCS errors are logged WARNING, never crash the worker
- Encoding offloaded to asyncio.to_thread to avoid blocking the loop
- Configurable via LATEST_FRAME_INTERVAL_SECONDS and LATEST_FRAME_QUALITY env vars

### Health & Monitoring
- Heartbeat every 30 seconds to backend `/internal/heartbeat`
- Report: camera status, frames processed, events detected, Gemini call count, errors
- If worker process dies, supervisor auto-restarts it (max 5 restarts)
- Log at INFO level for events, WARNING for retries, ERROR for failures

### Configuration
- All config via environment variables (pydantic-settings)
- Camera assignments via `cameras.json` file (path configurable via `CAMERAS_CONFIG` env)
- NEVER hardcode camera credentials in code — always from config file
- GCS credentials via `GOOGLE_APPLICATION_CREDENTIALS` env var
- Worker identity via `WORKER_ID` env var (unique per VM)

## Code Style
- Flat file structure (no nested packages) — small service, keep it simple
- Dataclasses for models (`CameraConfig`, `DetectedEvent`, `BoundingBox`)
- No classes for simple functions — use module-level functions for stateless logic
- Classes for stateful components (StreamIngest, RingBuffer, MotionDetector, GeminiClient)
- Type hints on all function signatures
- Docstrings only on public class methods — not on obvious internal helpers

## File Layout
```
worker/
├── main.py              # Entry point, signal handling
├── supervisor.py        # Manages camera workers, health checks
├── camera_worker.py     # Full pipeline per camera
├── stream_ingest.py     # FFmpeg subprocess management
├── ring_buffer.py       # Circular frame buffer
├── motion_detector.py   # Frame-diff motion gate
├── frame_sampler.py     # Adaptive rate control
├── gemini_client.py     # Gemini API with circuit breaker (+ shared parse_events)
├── openai_client.py     # OpenAI vision, via backend on edge boxes
├── vision_router.py     # Provider order + fallback
├── prompt_builder.py    # Camera-config-driven prompts
├── event_packager.py    # Annotate, clip, upload, post
├── gcs_uploader.py      # GCS upload
├── event_outbox.py      # Persist-first event outbox + staged delivery
├── api_client.py        # Backend HTTP client
├── config.py            # Environment config
├── models.py            # Dataclasses
├── person_tracker.py    # Pose/step-sequence tracking (ByteTrack-backed)
├── footfall.py          # Line-crossing counting (ByteTrack + LineZone)
├── sv_vendor/           # Vendored roboflow/supervision source — see VENDORED_FROM.md
└── cameras.json         # Camera assignments
```

## Running
```bash
# Ensure FFmpeg is installed
ffmpeg -version

# Configure
cp cameras.json.example cameras.json
# Edit cameras.json with your RTSP URLs

# Set env
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/gcp-key.json
export WORKER_API_KEY=your-backend-worker-key
export BACKEND_URL=http://localhost:8080

# Run
python3 main.py
```

## Critical Rules
- NEVER send frames to Gemini without motion detection gate
- NEVER store full video — only event snapshots + 10s clips (exception: the segment recorder's bounded rolling buffer on the box, on only while an agent asks for a longer window, never uploaded)
- NEVER expose camera credentials in logs or API responses
- ALWAYS validate Gemini JSON response before processing (may be malformed)
- ALWAYS use circuit breaker — runaway API calls = massive cost
- ALWAYS encode frames to 720p before sending — 4K frames waste tokens
- ALWAYS run FFmpeg with `-rtsp_transport tcp` for reliability over UDP
