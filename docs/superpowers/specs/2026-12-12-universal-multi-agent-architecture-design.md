# Nightwatch — Universal Multi-Source, Multi-Agent Architecture


> **Reference only.** Build from `2026-12-12-simple-plan.md`.
Date: 2026-12-12. Status: design proposal. Supersedes the per-camera pipeline model for new work; builds on `2026-08-12-edge-detection-architecture-design.md`.

## 1. Goal

Anyone connects any sources (IP cameras, NVRs, USB webcams, microphones, sensors) to a Nightwatch **node** — an edge box or the same software installed on a PC — and runs any number of **task agents** on those sources. Each agent has its own job (track the ball, check PPE, verify umpire decisions, count trucks), its own rules, its own recording and alert policy.

Constraints:
- Local models (YOLO-class detectors, trackers, pose, audio classifiers) make almost all decisions.
- Cloud vision AI is a last-resort verifier, invoked per incident, never per frame, always under a budget.
- Video stays on the node; only events, clips, and signaling leave it (unchanged principle).

## 2. Current state — what limits universality

Evidence from the code as of `398f00f`:

| Limitation | Where |
|---|---|
| One camera = one hardcoded pipeline (motion → pose → YOLO → Gemini). "Tasks" are fields on the camera (`enabled_events`, `step_sequence`, `counting_lines`), so a camera can't serve several independent jobs, and a job can't span several cameras | `agent/pipeline/camera_worker.py::_run_loop` |
| Every `CameraWorker` loads its own `YoloDetector`, `PoseDetector`, `ApiClient`, `GCSUploader` — N cameras = N model copies, no cross-camera batching | `camera_worker.py:34-58` |
| Inference runs on decoded full-resolution frames; no use of NVR sub-streams | `stream_ingest.py` |
| Clips are built from a Python deque of raw BGR frames, then re-encoded with FFmpeg — high RAM and CPU per camera | `ring_buffer.py`, `event_packager.py::_cut_clip` |
| If YOLO is disabled/unavailable, every sampled frame goes to Gemini | `camera_worker.py` (falls through to `gemini.analyze_frame`) |
| Gemini is called per frame, not per incident/track; usage isn't recorded | `camera_worker.py`, `gemini_client.py` |
| No audio sources, no non-video sensors, no clock alignment across sources | — |
| Two copies of the pipeline (`worker/` vs `agent/pipeline/`, 17 files already differ) and two copies of WebRTC signaling (`relay/webrtcsignal` vs `agent/webrtcsignal`) | repo |
| Duplicate/legacy agent modules: `internal/local_ui` + `internal/localui`, `internal/pairing` + `internal/devicepair`, `internal/transport` + `internal/republish` (relay path) | `agent/internal/` |

## 3. Core concepts

| Concept | Definition |
|---|---|
| **Source** | Anything producing a timestamped stream: RTSP/ONVIF camera or NVR channel, USB/UVC webcam, screen, microphone (USB/ALSA/WASAPI/CoreAudio), audio track of an RTSP stream, SRT/RTMP/WHIP push, file replay, MQTT/serial sensor (vibration, weight, RFID, PLC tag). |
| **Node** | The Nightwatch runtime on one machine. Same build on Pi/Jetson/NAS/x86 box/Windows/macOS/Linux PC/cloud VM. Replaces the agent/relay/worker split. |
| **Skill** | A reusable perception module: `object_detect`, `track`, `pose`, `ppe`, `plate_ocr`, `ball_track`, `audio_onset`, `audio_classify`, `scene_embed`. Runs **once per source** no matter how many agents consume it. |
| **Agent** | User-created task: binds 1..N sources + skills + rules → events, alerts, recordings. Many agents per node; one agent may span sources on several nodes at one site. |
| **Template / Pack** | Prebuilt agent sets per domain: Home, Factory, Retail, Cricket. |

## 4. Architecture

```
                         ┌──────────────────── Cloud control plane (backend) ─────────────────────┐
                         │ sources registry · agent specs (versioned) · deployments · model registry│
                         │ event store · alert engine · budgets · digests · dashboards              │
                         └───────────▲──────────────────────────────▲──────────────────▲─────────────┘
                     control WS (spec deploy, heartbeat, signaling) │ events (outbox)  │ signed uploads
                                     │                              │                  │
┌─────────────────────────────────── NODE ──────────────────────────┴──────────────────┴─────────────┐
│                                                                                                    │
│  INGEST (Go)                 RECORDER (Go)              PERCEPTION RUNTIME (one process/accelerator)│
│  per-source reader           ffmpeg -c copy segments    model server: shared weights, dynamic batch │
│  HW decode, sub-stream       rolling local retention    demand-driven scheduler (fps/res per skill) │
│  clock stamp (NTP/PTP)       clip = time-range cut      trackers per source                         │
│        │ frames (shm ring)          ▲                          │ observations                       │
│        │ audio  (shm ring)          │ clip requests            ▼                                    │
│        └───────────────────────────►│◄──────────────  AGENT RUNTIME                                 │
│                                     │                  compiled agent specs → state machines        │
│                                     │                  multi-source fusion on aligned timestamps    │
│                                     │                          │ events (+needs_verification)       │
│                                     │                          ▼                                    │
│                                     │                  ESCALATION BROKER                            │
│                                     │                  T2 local models → T3 cloud VLM (budgeted)    │
│                                     │                          │                                    │
│                                     └──────────────────  OUTBOX (persist-first, idempotent IDs)     │
│  LIVE VIEW: embedded WebRTC (pion), STUN → coturn                                                   │
└────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 Ingest (Go)
- One reader per source; decoded **once**, published to a shared-memory ring buffer readable by perception without copying.
- Two video planes per camera: the NVR **sub-stream** (e.g. 640×360) for inference, the **main stream** only for recording and clips. Where only one stream exists, downscale once in ingest.
- Hardware decode where available (VAAPI/QSV, NVDEC, Jetson NVDEC, Rockchip/RPi V4L2 M2M, VideoToolbox, D3D11VA).
- Audio: PCM chunks (16 kHz for classification, 48 kHz+ for transient work) into an audio ring.
- Sensors: MQTT/serial/Modbus readers emit scalar samples on the same bus.
- **Clock:** every frame/sample carries node monotonic time + wall time. NTP by default; PTP (IEEE 1588) for multi-node venues where fusion needs sub-frame alignment. Per-source fixed latency offset is measured during setup (flash/clap calibration) and stored on the source.

### 4.2 Recorder (Go)
- Continuous `ffmpeg -c copy` segmenting (no re-encode) of main streams to local disk with size/time retention per source, optional per agent ("record only when agent X is active").
- Clips are a time-range cut across one or more sources (`[t-5s, t+5s]` from batsman, bowler, stump cams + stump-mic audio), muxed without re-encode.
- Replaces the Python raw-frame `RingBuffer` + re-encode path.

### 4.3 Perception runtime (one process per accelerator)
- **Model server:** each model loaded once; requests from all sources batched (e.g. up to 8 frames or 10 ms). ONNX Runtime execution providers: TensorRT/CUDA, OpenVINO (Intel iGPU/NPU), CoreML (Mac), DirectML (Windows), plus NPU backends (Hailo, RKNN) for Pi-class boxes. INT8 quantized variants by default.
- **Demand-driven scheduler:** a skill runs on a source only if some deployed agent subscribes to it; fps/resolution = max requested by subscribers, lowered by motion/audio gates and by the capacity governor (extends existing `capacity.py`). No agent → only the recorder runs.
- **Trackers** per source (existing vendored ByteTrack + smoother).
- Output: **observations** `{source_id, ts, skill, tracks[], attrs}` on the local bus. Observations never go to the cloud; only aggregates (counts, histograms) do.

### 4.4 Agent runtime
Agents are declarative specs compiled to state machines (generalises the existing `step_sequence` compiler). Built-in primitives:

| Primitive | Examples |
|---|---|
| `zone` (enter/exit/dwell/occupancy) | restricted area, dock occupancy, crease |
| `line_cross` (directional count) | footfall, trucks in/out |
| `presence/absence` of class on track | PPE missing, no supervisor present |
| `proximity` between classes | person ↔ forklift < 2 m (with homography) |
| `speed/trajectory` | speeding vehicle, ball path |
| `pose_state` / `pose_sequence` | umpire signals, procedure steps |
| `audio_event` | onset, class (alarm, glass, impact, edge) |
| `sensor_threshold` | vibration, temperature, PLC state |
| `fuse` (within Δt across sources) | audio onset ±15 ms of ball-near-bat |
| `count/rate` windows | units per hour, idle time |
| `compare` (decision vs evidence) | umpire signal vs fused evidence |
| `verify` | send to escalation broker with a question |

Example — factory:

```yaml
agent: forklift-pedestrian-safety
sources: [cam-dock-1, cam-dock-2]
skills: [object_detect:vehicles_people@v3, track]
rules:
  - when: proximity(person, forklift) < 2.0m for 0.5s
    severity: high
    record: {pre: 5s, post: 10s}
    alert: [whatsapp:shift-lead, siren:dock-1]
  - when: zone(walkway).contains(forklift) for 3s
    severity: medium
budget: {verify_per_day: 0}   # never calls cloud AI
```

Example — cricket (edge detection):

```yaml
agent: edge-detector
sources: [cam-batsman-hs, cam-side-on-hs, mic-stump]
skills: [ball_track@v1, object_detect:bat@v1, audio_onset]
rules:
  - when: fuse(audio_onset(mic-stump, band: 2-8kHz),
               ball_track.min_distance(bat) < 5cm, within: 15ms)
    emit: possible_edge
    evidence: {sources: all, window: [-1s, +1s]}
  - when: compare(umpire-signals.decision, possible_edge) == conflict
    emit: decision_review_flag
    route: match-referee
budget: {verify_per_match: 20}
```

### 4.5 Escalation broker — the AI cost ladder

| Tier | What | Cost | Runs |
|---|---|---|---|
| T0 | Signal gates: frame diff/motion, audio RMS/onset, sensor thresholds, schedules | ~0 | always, gates everything above |
| T1 | YOLO detector + tracker + agent rules | local ms | when T0 active and an agent subscribes |
| T2 | Specialised local models: pose, fine-tuned detectors (PPE, forklift, ball), open-vocabulary detector for text-defined classes, OCR, audio classifier, CLIP-style embeddings for "differs from reference scene" | local tens of ms | on demand from T1 rules |
| T3 | Cloud VLM (Gemini Flash-Lite → Flash → Pro) | per call | only via broker |

T3 is called only when:
1. a rule says `verify` (e.g. confirm a high-severity alert before paging someone);
2. T1/T2 confidence is in the grey band or models disagree;
3. T0 activity persists for N seconds with **no known class** detected (unknown-object case);
4. a human asks (chat, digest, incident summary).

Cost controls inside the broker:
- **Per track / per incident, not per frame:** one verdict per new track or incident, cached for the track's life.
- **Crop + downscale:** send the track's ROI at ≤512 px, not the full frame.
- **Multi-frame grids:** 4–9 key frames tiled into one image for temporal questions.
- **Verdict cache:** key `(source, zone, class, perceptual hash)` with TTL.
- **Model cascade:** cheapest model first; escalate model size only on low confidence.
- **Batch API** for non-urgent work (digests, nightly audits).
- **Budgets enforced on the node:** token buckets per agent/site/org; when exhausted, the T2 verdict stands and the event is marked `unverified`.
- **Metering:** record `usage_metadata` tokens and cost per agent/source/model (closes the existing gap).
- **Learning loop:** every T3 verdict and operator feedback becomes a labelled sample; periodic fine-tunes of T1/T2 models per pack (and optionally per customer). KPI per agent: **escalation rate**, which should fall release over release.

### 4.6 Outbox and uplink
- Persist event + media references + stable `client_event_id` locally before any network call; upload and ingest are independently retried stages; backend deduplicates on `(org_id, client_event_id)`. (Closes gap-review A4/A6.)
- Control WebSocket unchanged in role; adds `deploy_agent`, `remove_agent`, `pull_model` commands and per-agent health in heartbeat.
- Models distributed from a signed registry (GCS signed URLs), cached on the node, versioned per agent spec.

### 4.7 Cloud control plane (backend)
New/changed entities:

```
sources(id, org_id, site_id, node_id, kind, uri_or_device, caps{fps,res,audio}, clock_offset_ms)
nodes(id, org_id, site_id, platform, accelerators, capacity, version)     -- evolves `agents`
agent_specs(id, org_id, site_id, name, template, spec JSONB, version, status, budget)
agent_deployments(agent_spec_id, node_id, version, state, last_error)
models(id, name, version, task, license, sha256, url, accelerators[])
events  + agent_spec_id, source_ids[], decided_by_tier, verified, client_event_id
```

- Spec validation and compilation happen in the backend; nodes receive a compiled, signed plan.
- A multi-node agent (stadium with 3 boxes) is split by the backend into per-node sub-plans plus a fusion step on one designated node.
- Prerequisites from the gap review: tenant scoping on internal writes, Redis pub/sub for multi-worker fan-out, scheduler dependency.

## 5. Domain packs

### 5.1 Factory / manufacturing
Fits the current YOLO stack almost directly. Agents: PPE (helmet/vest/gloves), restricted zones, forklift–pedestrian proximity, truck dock occupancy + plate OCR + turnaround time, worker zone dwell/idle, line-crossing counts, smoke/fire, spill/obstruction in walkways. Expected T3 use: near zero; verification only for high-severity alerts.

### 5.2 Cricket
Hardware requirements are part of the design:
- Ball tracking for trajectory/LBW needs high-frame-rate (≥120 fps, ideally global shutter) cameras, multi-camera calibration, and sync well under one frame. 25–30 fps CCTV cannot do this.
- Edge detection needs a stump microphone sampled at ≥48 kHz with audio/video alignment within a few ms (PTP or a shared timecode/genlock source).

Agents:
| Agent | Sources | Method |
|---|---|---|
| Delivery segmentation | bowler/side-on cam | bowler run-up pose + ball release detection |
| Ball tracking | ≥2 high-speed cams | small-object detector + Kalman/physics model, triangulation |
| Umpire signals | umpire cam | pose sequence classifier (out, four, six, wide, no-ball, bye, leg-bye) |
| Edge / snicko | stump mic + batsman cam | audio onset fused with ball–bat proximity |
| Front-foot no-ball | crease cam (high fps) | foot keypoints vs popping-crease line |
| Run-out / stumping | stump/square-leg cams | bails-off frame vs bat/foot crossing frame |
| Score | scoreboard cam or official scoring feed | OCR, or integrate the feed directly (cheaper and exact) |
| Decision review | outputs of the above | `compare` umpire decision vs evidence → flag to match referee with synced multi-angle clip |

Outputs are flags with evidence for a human referee.

## 6. Optimisations

### 6.1 Node (agent)
1. Decode once, share frames via shared memory; inference on sub-stream.
2. One model instance per accelerator, dynamic batching across sources.
3. Demand-driven skills; idle sources cost only the recorder.
4. Segment-copy recorder; drop raw-frame ring buffer and re-encode.
5. Accelerator execution providers + INT8 models.
6. Persist-first outbox, idempotent events.
7. Packaging: one Go binary + one embedded Python runtime (or PyInstaller bundle). Installers: Windows service, macOS launchd, Linux systemd/Docker, Jetson/Pi images. Signed auto-update with staged rollout.
8. PC capture: local cameras/mics via FFmpeg device inputs (DirectShow/Media Foundation, AVFoundation, V4L2/ALSA).
9. Capacity governor extended to GPU/NPU and per-agent priority (safety agents degrade last).

### 6.2 Relay
- Remove the gRPC tunnel, RTSP republish, and MJPEG fallback. Cameras with no local node are served by a **cloud node**: the same node software in a VM pulling RTSP directly or accepting SRT/RTMP/WHIP push. This keeps the existing cloud-VM exception (video reaches a cloud VM only for customers who choose this mode).
- Keep coturn for live-view NAT traversal.
- Result: one codebase for detection, one for signaling.

### 6.3 Backend
- Control-plane role only; never in the media path.
- Redis pub/sub for event fan-out and agent command routing (gap A2).
- Budget enforcement mirrored server-side for reporting; the node is the enforcement point.

## 7. What to cut

| Cut | Reason | Replacement |
|---|---|---|
| `relay/` (gRPC tunnel, RTSP republish, `webrtcsignal` copy) | duplicate path, extra VM cost | cloud node + coturn |
| `worker/` | drifted copy of `agent/pipeline/` | cloud node mode |
| `agent/internal/transport`, `agent/internal/republish` | relay-only | — |
| `agent/internal/local_ui` or `localui` (one of them), `internal/pairing` (legacy localui pairing) | duplicates | `devicepair` + one UI |
| `agent/pipeline/mjpeg_server.py` | fallback leg for cloud worker only | WebRTC + snapshot |
| `agent/pipeline/vercel_app.py`, `vercel.json`, `mlops_demo/`, `test_webcam.py` | non-runtime files in the edge image | move to `tools/` |
| `agent/pipeline/nightwatch_locate.py` default backend | references a research-only licensed model | open-vocab detector with a commercial licence, as a T2 skill |
| Gemini-per-frame fallthrough when YOLO is off | uncapped cost | broker only; T1/T2 verdict + `unverified` |
| Raw-frame `RingBuffer` + clip re-encode | RAM/CPU per camera | segment recorder |
| Committed binaries `agent/agent`, `relay/nightwatch-relay` (25 MB each) | repo bloat | CI release artifacts |

## 8. Licensing and model choices
- `yolo26n.onnx` / `yolo26n-pose.onnx` are Ultralytics weights under AGPL-3.0; shipping them in a commercial closed product requires an Ultralytics Enterprise licence. Apache-2.0 alternatives for detection: RF-DETR, D-FINE, RT-DETR, YOLOX. Pose: RTMPose (Apache-2.0). Decide before packs ship.
- Each `models` row records its licence; the registry refuses to deploy a model whose licence is not cleared for the org's plan.

## 9. Migration plan

| Phase | Scope | Exit criterion |
|---|---|---|
| 0 | P1 fixes from `docs/superpowers/plans/2026-12-12-project-gap-review.md` | negative tenant tests pass; scheduler runs; pub/sub fan-out |
| 1 | Node refactor without product change: shared model server, sub-stream inference, segment recorder, outbox + idempotent ingest | same events on the replay test set; lower CPU/RAM per camera than baseline |
| 2 | `sources`, `agent_specs`, `agent_deployments`; agent runtime; existing camera config auto-migrated to one "default agent" per camera; UI agent builder from templates | existing customers see no behaviour change |
| 3 | Escalation broker, budgets, usage metering, feedback dataset | escalation rate and cost per agent visible in `/usage` |
| 4 | Audio + sensor sources, audio skills, multi-source fusion, clock calibration, PTP option | fused audio/video event within target Δt on test rig |
| 5 | Factory pack (pilot), then Cricket pack with dedicated high-fps cameras + stump mic | pack acceptance tests on recorded footage |
| 6 | Remove `relay/` and `worker/` once cloud-node mode carries all fallback customers | no traffic on relay for 30 days |
