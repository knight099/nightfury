# Nightwatch — Agent Rules (Root)

## Project Overview
AI-powered CCTV event intelligence SaaS platform. Three services:
- **backend/** — FastAPI REST API + WebSocket + Digest service + alert action queue (Python)
- **frontend/** — Next.js dashboard (TypeScript)
- **agent/** — the edge box (Go) — runs on customer premises, pulls RTSP from the NVR, supervises the detection pipeline (`agent/pipeline/`, Python: FFmpeg → motion → YOLO → Gemini/OpenAI only when needed) and answers WebRTC live view in-process, talking directly to backend.

The old cloud `worker/` and `relay/` (cloud-VM fallback path) were deleted in 2026-12. Every camera, including a "direct RTSP" one, is analysed by an edge box; a camera with no agent is analysed by nobody.

## Home-camera plugin (consumer onboarding)
Lets non-technical users connect home NVRs (CP Plus, Hikvision, Dahua, etc.) without port-forwarding or a PC.

**Deployment: self-contained edge box, direct to backend, nothing in between.** See `docs/superpowers/specs/2026-08-12-edge-detection-architecture-design.md` for the full design.
- **Capture:** small Docker LAN agent (edge box: Pi / NAS / on-prem server) auto-discovers NVR via ONVIF on a periodic sweep, plus an on-demand `scan_now` command (backend pushes `{"type":"scan_now"}` down the control WebSocket, rate-limited to one scan per 10s) so the wizard doesn't make the customer wait out a fixed interval. Falls back to manual RTSP URL entry per brand.
- **Detection runs on the edge box, not the cloud.** The Go agent supervises a Python pipeline sidecar (`agent/pipeline/`: FFmpeg → motion gate → shared YOLO → Gemini or OpenAI vision only when YOLO can't decide → event packaging) as a restarting child process. No continuous video tunnel to the cloud; only small event payloads and on-demand live view ever cross the network.
- **Control plane:** one persistent, device-token-authenticated control WebSocket (`WS /api/agents/me/control`) direct from agent to backend — carries merged agent+pipeline heartbeat, WebRTC signaling (SDP/ICE) for live view, and fire-and-forget commands (`scan_now`, `resolve_channels`) via `ControlRegistry.send_command` — distinct from the WebRTC-only `request_signal` path, since commands have no synchronous answer to wait on. Also carries `edge_output` (siren/strobe switching, see `agent/internal/control/outputs.go`, configured by `NW_OUTPUTS`).
- **Pairing:** crypto-secure 6-digit code (`crypto/rand`, not `math/rand`) issued by the agent itself and shown as a QR code (`agent/internal/devicepair/display.go`) pointing at a short-lived opaque claim URL, plus the digits as a fallback for displays a phone camera can't focus on. Backend also issues a matching opaque one-time claim token (`POST /api/devices/provision` → `claim_url`), stored in Redis with a TTL and deleted on first use — the QR/URL never carries the device token itself. Once claimed, the agent holds a long-lived device token bound to its pubkey; the same token also authenticates the pipeline sidecar's own calls to backend (`/internal/*` accepts this Bearer token alongside the legacy static `X-Worker-Key`).
- **Guided wizard (`/app/cameras/connect`):** one explicit state machine (`waiting_claim → paired → scanning → cameras_selected → stream_verified → zones_saved → alert_verified → protected`), derived server-side by `backend/app/services/onboarding_status_service.py` from facts already in Postgres/Redis and served by `GET /api/agents/{agent_id}/onboarding-status` — the wizard renders whatever that returns and keeps no step state of its own, so a refresh or resuming on a different device lands on the same step. NVR credentials are prompted once (`POST /api/agents/{agent_id}/nvr-channels`, Redis-only, 120s TTL, deleted on read, never logged or persisted) and enumerate the NVR's channels as a checklist; `Camera.last_frame_at` is gated on the heartbeat's `frames_processed > 0` (not just an opened stream) so "stream verified" means a decoded frame, catching a wrong NVR password before the customer draws a zone. Final steps: `POST /api/alerts/test` (delivery-only, no Gemini call, no Event row) and `GET /api/agents/{agent_id}/walk-test` (polls for a real Event since a timestamp, up to 2min). Design: `docs/superpowers/plans/2026-08-20-guided-onboarding-wizard.md`.
- **Live view (on demand only):** frontend requests → backend mints a short-lived signed view request, forwards it down the control WebSocket → agent's embedded WebRTC stack (`agent/webrtcsignal/`, pion/webrtc) answers directly → media negotiates browser ⇄ edge box (STUN first, coturn TURN fallback for symmetric NAT/CGNAT, see `deploy/coturn/`). Backend and TURN never see media, only signaling.
- **Uploads:** pipeline sidecar requests a signed GCS upload URL from backend (`POST /api/edge/upload-url`, org-scoped) and PUTs snapshot/clip directly — no GCS service-account key on customer-owned hardware.
- **Persist-first event outbox:** every event is written to disk on the box (`agent/pipeline/event_outbox.py`: SQLite row + snapshot/clip under `$NIGHTWATCH_STATE_DIR/outbox`, which the Go agent passes) before any network call. Delivery runs in stages, each result stored before the next: upload the snapshot, upload the clip, then `POST /internal/events` with `client_event_id` = the outbox key. The backend dedupes on `(org_id, client_event_id)` (partial unique index), so a retried POST returns `duplicate: true` and runs no alerts. Exponential backoff per event; the supervisor drains every `OUTBOX_DRAIN_INTERVAL_SECONDS` (10s). Bounded by `OUTBOX_MAX_BYTES` (2 GiB) / `OUTBOX_MAX_ROWS` (10k): clips of the oldest events go first, then whole oldest events, every drop counted. The backlog (`pending`, `oldest_seconds`, `bytes`, `dropped`) rides each heartbeat as `event_backlog` and shows on `/fleet`
- **Gemini credentials:** pipeline sidecar exchanges its device token for a short-lived (≤30min) Vertex AI token via backend's broker (`POST /api/edge/gemini-token`) — no static Gemini key on the device; revoking the device token kills Gemini access within one TTL window.
- **OpenAI (ChatGPT) vision:** second provider beside Gemini. `VISION_PROVIDERS` (default `gemini,openai`) sets the order in `agent/pipeline/vision_router.py`; the next provider is tried only when the previous could not answer, never on "no events". OpenAI has no short-lived token, so the box calls `POST /api/edge/vision/openai` (device token) and the backend holds `OPENAI_API_KEY`; per-box daily cap `OPENAI_EDGE_DAILY_CAP_PER_AGENT`. Only the motion/YOLO-escalated frames cross, never a stream. `OPENAI_BASE_URL` takes any OpenAI-compatible endpoint (Azure, gateway).
- **Summaries:** Digest service runs scheduled morning (covers prior night) + evening (covers day) recaps per org timezone, plus on-demand `POST /api/digests` with custom range. Operates on event metadata only (no raw video to Gemini), one Gemini text call per digest. Delivered via existing WhatsApp/email alert engine + new `/digests` dashboard page. Per-org daily Gemini spend cap.
- **Empty windows:** templated "all quiet" digest, no Gemini call.
- **Gemini failure:** one retry, then fallback degraded digest from event metadata so users always receive something.

## Running Locally

### One-command start (recommended)
```bash
./start.sh
```
Starts backend → agent (+ its pipeline sidecar) → frontend.
Uses cloud DB (Neon) + cloud Redis (Upstash) — no Docker needed for deps.
All logs go to `/tmp/nightwatch-*.log`. Press Ctrl+C to stop everything.

**Prerequisites:**
- `uv` installed (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- `go` 1.21+ installed
- `node` 20+ + `npm` installed
- `ffmpeg` installed (for the pipeline)
- `backend/.env` filled in (copy `backend/.env.example`)
- `agent/.env` to start the agent (optional)

### Run each service independently

**Backend (port 8080):**
```bash
cd backend
cp .env.example .env   # fill in POSTGRES_URL, REDIS_URL, secrets
uv run alembic upgrade head   # run once to apply DB migrations
uv run uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

**Agent (device-initiated pairing, default):**
```bash
cd agent
go build -o nightwatch-agent ./cmd/agent/
rm -f state/token.json state/device_id   # force re-pair if already paired
BACKEND_URL=http://localhost:8080 ./nightwatch-agent
# Agent logs: DEVICE PAIRING CODE: NW-XXXX
# Go to http://localhost:3000/cameras/connect → "Nightwatch Device" → enter code
```

Set `AGENT_PAIR_MODE=localui` to use the legacy dashboard-code → local web-UI flow instead.

**Frontend (port 3000):**
```bash
cd frontend
npm install
npm run dev
```

### Testing device-initiated pairing locally (no Pi needed)
```bash
# 1. Start backend + frontend (./start.sh or independently above)
# 2. Delete old agent state to force re-pair
rm -f agent/state/token.json agent/state/device_id
# 3. Run agent pointing at local backend
cd agent && BACKEND_URL=http://localhost:8080 ./nightwatch-agent
# 4. Copy the NW-XXXX code from agent logs
# 5. Open http://localhost:3000/cameras/connect → Nightwatch Device → enter code
```

---

## Running in Production

### Infrastructure overview
| Service  | Host                          | Notes                                      |
|----------|-------------------------------|--------------------------------------------|
| Backend  | Vercel (serverless) or Cloud Run | `POSTGRES_URL`, `REDIS_URL` from Supabase/Upstash; also brokers GCS upload URLs, short-lived Vertex AI tokens and OpenAI vision calls for edge boxes. Runs as several instances: dashboard broadcasts and box control requests cross instances on Redis pub/sub (`app/core/bus.py`), scheduled sweeps and digests run once per tick (`run_once`), the action dispatcher claims rows with SKIP LOCKED |
| Agent (edge box) | Customer's LAN device | Outbound-only (control WebSocket + HTTPS), no inbound ports needed. Runs `agent/pipeline/` (detection) + `agent/webrtcsignal/` (live view) in-process |
| coturn   | Small VM, public IP          | TURN fallback for live view when direct WebRTC P2P fails (symmetric NAT/CGNAT); see `deploy/coturn/` |
| Frontend | Vercel                       | Static Next.js build                       |

### Backend — Cloud Run or Vercel
```bash
# Env vars to set (Secret Manager / Vercel dashboard):
POSTGRES_URL=postgresql+asyncpg://...
REDIS_URL=rediss://...
SECRET_KEY=<32-byte random hex>
WORKER_API_KEY=<random, >=16 chars; legacy X-Worker-Key>
STREAM_TOKEN_SECRET=<random, >=16 chars; live-view tokens>
# Outside DEBUG, if any of the three secrets above is a "change-me"
# placeholder or shorter than 16 chars, the API boots but answers every
# route except /healthz and /readyz with 503 naming the variables to set
# (/readyz reports them under checks.config).
# Browsers can only call the API from APP_PUBLIC_URL, DASHBOARD_BASE_URL or
# CORS_EXTRA_ORIGINS (comma-separated): add the dashboard's domain there.
TWILIO_ACCOUNT_SID=...        # SMS + phone-call alerts
TWILIO_AUTH_TOKEN=...
TWILIO_FROM_NUMBER=+1...
OPENAI_API_KEY=...            # optional: OpenAI vision for edge boxes
TRUSTED_PROXY_HOPS=1          # proxies in front of the backend (rate-limit IP)
SUPER_ADMIN_USERNAME=super_nightvision
SUPER_ADMIN_PASSWORD=<strong password>
GCS_BUCKET=nightwatch-prod
GOOGLE_APPLICATION_CREDENTIALS=/secrets/gcs-sa.json

# Apply migrations once (run from local or CI):
cd backend && uv run alembic upgrade head
```

### Agent — Customer device (Pi / NAS / OpenWRT)
```bash
# Download pre-built binary or build from source:
curl -L https://releases.yourdomain.com/agent/latest/nightwatch-agent-linux-arm64 -o nightwatch-agent
chmod +x nightwatch-agent

# Run — device-initiated pairing (default):
BACKEND_URL=https://api.yourdomain.com ./nightwatch-agent
# Agent prints NW-XXXX — customer enters it at yourdomain.com/cameras/connect

# Or via Docker:
docker run -d --name nightwatch-agent \
  --network host \
  --restart unless-stopped \
  -e BACKEND_URL=https://api.yourdomain.com \
  -e NW_OUTPUTS='{"siren-1":{"on":"http://10.0.0.50/relay/0?turn=on","off":"http://10.0.0.50/relay/0?turn=off"}}' \
  -v /var/lib/nightwatch:/data \
  nightwatchhq/agent:latest
# NW_OUTPUTS (optional) maps siren/strobe names used in alert rules to the
# LAN URLs that switch them; the backend sends {"type":"edge_output"}.
# Pipeline knobs: USE_SUBSTREAM, GEMINI_MIN_INTERVAL_SECONDS,
# GEMINI_DAILY_CAP_PER_CAMERA, VISION_PROVIDERS.
```

### Frontend — Vercel
```bash
cd frontend
# Set in Vercel dashboard:
NEXT_PUBLIC_API_URL=https://api.yourdomain.com

# Deploy:
vercel --prod
# Or via GitHub Actions (see .github/workflows/deploy.yml)
```

### CI/CD
`.github/workflows/ci.yml` runs on every pull request, and `deploy.yml` calls it first, so nothing deploys unless it passes:
- Backend: `uv sync --frozen`, app import, `alembic upgrade head` → `downgrade base` → `upgrade head` on an empty Postgres, `/readyz` must answer ready, pytest against a separate throwaway database, then the production Docker image is built and imports the app
- Edge: pipeline pytest; agent `go vet`, `go test`, and linux/arm64 + amd64 builds
- Frontend: `npm ci && npm run build`

`deploy.yml` then builds the backend image, runs `alembic upgrade head` from that image as the `nightwatch-migrate` Cloud Run job (a failed migration stops the deploy), deploys, and checks `/readyz`. Frontend deploys to Vercel after the backend.

Health: `/healthz` (alias `/health`) is liveness only and never touches a dependency. `/readyz` returns 503 unless the database answers, Redis answers, and the schema is at this code's alembic head.

The backend has one dependency list, `pyproject.toml` + `uv.lock`; the Dockerfile installs from it.

---

## Current Project Status (What's Done)

### Backend (119 API paths, 23 tables, 32 migrations)
- FastAPI + SQLAlchemy 2.0 async + PostgreSQL + Redis
- Auth: username/password, Argon2id hashing, AES-256-GCM encrypted Redis sessions, brute-force lockout, session binding (IP+UA), idle/absolute expiry
- Multi-tenant isolation on every query: `org_id` filter **plus** `scope_to_sites(...)` for per-site restriction (`users.sites_access`). Both halves are required — see Cross-Service Rules
- Super admin: bypasses org filters by role, CRUD all orgs/users, change passwords, force-logout, view sessions, and **impersonate** any non-super-admin user ("Login as" in `/admin`). Has its own org (`nightwatch-hq`) for its own cameras and testing
- Alert engine with per-site scoping and an escalation ladder (unacknowledged events climb to the next rung)
- WebSocket: per-org real-time event broadcast, filtered per subscriber by site scope
- Internal edge endpoints: event ingestion, batched heartbeat, agent-scoped camera assignments, setup jobs
- Scheduled work: digests, escalation sweep (1min), fleet-health/failover sweep (1min), retention purge (nightly)

### Edge pipeline (`agent/pipeline/`)
- Full stream-to-event pipeline: FFmpeg (NVR sub-stream when derivable, main-stream fallback) → motion detect → shared YOLO gate (one model per box) → Gemini or OpenAI vision → event package → upload
- Motion detection + YOLO gating cut vision calls sharply; adaptive sampling (1fps idle, 5fps active) with deduplication; per-camera vision cap (one call per `GEMINI_MIN_INTERVAL_SECONDS`, `GEMINI_DAILY_CAP_PER_CAMERA` a day)
- Each event records the model that produced it (`ai_model`: yolo26n, yolo26n-pose, the Gemini or OpenAI model)
- Pose detection + step-sequence tracking for procedure monitoring
- Footfall line-crossing counting (estimates — see Footfall below)
- Self-sizing capacity, graceful degradation, batched heartbeat, setup-job polling
- Supervisor manages multiple cameras, health reporting, auto-restart

### Frontend (36 routes, builds clean)
- Next.js App Router + TypeScript + Tailwind + shadcn/ui; charcoal-black theme by default, pure-white light theme via the sun/moon toggle (`components/shared/ThemeToggle.tsx`, `<html data-theme>`, saved as `nw-theme`). Every colour is a token in `src/app/theme-tokens.css` (dark + light value); buttons are glass (`.glass-btn`)
- Core: login, dashboard, events (+ detail, feedback, incident status), cameras (+ per-camera view, zones, sequences), alerts, digests, settings, usage, admin
- Estate: `/fleet` (appliance capacity + coverage), `/wall` (video wall), `/map` (camera adjacency), `/setup` (agentic camera setup)
- 11-step onboarding tour, help widget, persistent chat side panel (Ctrl/Cmd+K)
- Typed API client + Zustand auth store + TanStack Query

### Mall / estate scale (COMPLETE)
Design + gap analysis: `docs/superpowers/plans/2026-08-18-mall-scale-architecture.md`
- **Camera placement**: backend is the assignment authority. `GET /internal/assignments` is scoped to the calling agent (it previously returned every camera in the database — a cross-tenant leak). A deterministic, sticky, pin-respecting bin-packer distributes cameras across the appliances at a site
- **Self-sizing appliances**: capacity is measured from CPU/RAM then revised from observed load with hysteresis. `max_cameras` is an operator ceiling, not the number. Over capacity degrades sampling across all cameras rather than silently dropping some
- **Fleet visibility**: `/fleet` shows coverage (analysed/configured), per-appliance capacity, staleness, and `unassigned` cameras with the remedy stated as a number
- **Failover**: a silent appliance is marked offline; the reconciler relocates its cameras or exposes them as unassigned, and the org is notified. A recovered box is returned to service on its next heartbeat
- **Incident workflow**: `events.status` (new/acknowledged/resolved/dismissed) kept strictly orthogonal to the detection-quality `feedback` fields, plus a shift-handover filter
- **Retention**: per-org `retention_days` in `organizations.settings`; absent or zero means keep forever (opt-in by design)
- **Per-site AI budgets**: one busy site can no longer exhaust the whole org's daily spend
- **Verified to scale**: placement holds from 4 to 800 cameras (planner <10ms, reconcile <40ms, idempotent at every size); event queries run 2–6ms at 360k events / 400 cameras

### Cross-camera journeys (COMPLETE)
- Operator-drawn adjacency (`camera_connections`) plus event timing correlates activity across cameras into a path
- `build_journey` walks both ways from the opened event (any route the map allows: 1→3→2, 2→1→3→1, …; the same path whichever event on it is opened), only through events of the same kind (person-like, vehicle, animal), and allows a return to a camera after 60s (`MIN_RETURN`; quicker is someone standing in an overlap). With re-ID on, a candidate scoring below its descriptor's `rule_out` is ruled out as clearly somebody else (keeps two people who cross apart); the next sighting in time still wins, never the best score further on. Ruling out at the match threshold instead dropped most real links: on recorded CCTV one person seen twice scores well under it. Steps carry `is_seed` and `appearance_score`
- Shown on the event page (`JourneyCard`, "Show on map") and drawn on `/app/map?event=<id>` (numbered stops, gold path). The assistant's `trace_journey` tool returns the same path plus look-alikes
- The summary sentence is templated, never model-generated, so the "may or may not be the same person" caveat cannot drift into a certainty. Tests: `backend/tests/services/test_journeys.py`
- Design: `docs/superpowers/specs/2026-08-13-camera-map-journeys-design.md`

### Footfall counting (COMPLETE — estimates only)
- Operator draws a counting line; directional crossings are counted off the YOLO person detections the gate already produces (no extra inference)
- Built on tracking **without** re-identification, so it over-counts on occlusion and under-counts in crowds. Honest as relative trend, dishonest as absolute counts — the API returns `estimate: true` plus a caveat string so a client cannot render it as a turnstile figure by omission
- Stored as raw per-heartbeat buckets, never a running total

### Cross-camera re-identification (COMPLETE — opt-in, appearance similarity)
- Off by default per org (`organizations.settings['reid_enabled']`; owner switch on `/app/settings` → Workspace, `PUT /api/settings/org/reid`). Switching it bumps every box's `assignment_version` (assignments carry `reid`); switching off deletes every stored vector of the org
- The box (`agent/pipeline/reid.py`) describes each person box in an event frame, on CPU, per event: `stripes-v2` = six body stripes × (16×4 hue/saturation colour, brightness, gradient texture), centre-weighted, Hellinger, L2, ~2 ms a crop. `REID_MODEL_PATH` swaps in any OSNet-style ONNX re-ID model (256×128 input); OpenCV zoo's `person_reid_youtu_2021nov.onnx` (107 MB, ~37 ms a crop on 4 x86 cores) was measured. Vectors ride the event payload as `appearance`
- **Thresholds are per descriptor** (`reid.thresholds(model)`; scores from different descriptors are never compared): `stripes-v2` min 0.83 / strong 0.86 / rule_out 0.35 (`REID_MIN_SCORE`, `REID_STRONG_SCORE`, `REID_RULE_OUT_SCORE`); legacy `stripes-v1` 0.88 / 0.93 / 0.38 for boxes not yet upgraded; any `onnx:*` 0.68 / 0.71 / 0.30 (`REID_ONNX_*`). min = 5% of different-people pairs pass, strong = 1%, rule_out keeps ≥95% of same-person pairs (ONNX 97.6%). Measured with `agent/pipeline/tools/footage_eval.py` (YOLO → ByteTrack → describer on a video file; tracks as identity) on six public CCTV clips (Intel IoT sample videos: store aisle, warehouse, corridors). Same-person recall at the 5% point: stripes-v1 39%, stripes-v2 44%, ONNX 56%. Live journeys from real crops with a real decoy reaching the next camera first: timing alone 0/28 right, stripes-v2 15/28, ONNX 23/28; with no decoy stripes-v2 28/28, ONNX 25/28
- Backend stores them in `person_sightings` (RLS by org and site, ON DELETE CASCADE with the event, so retention covers them) only for orgs with it on. `GET /api/events/{id}/appearance-matches` compares by cosine against the same descriptor at the same site within `REID_WINDOW_MINUTES` (60) either side: matches ≥ `REID_MIN_SCORE` (0.88), "strong" ≥ `REID_STRONG_SCORE` (0.93), plus a trail of the best match per camera. Shown on the event page beside the snapshots
- **Similarity, not identity**: people dressed alike score high, a changed jacket scores low, infrared night frames carry no colour (stripes-v1 cannot separate same-brightness clothing at night). Thresholds were set on synthetic crops; an ONNX model needs its own thresholds. Every response carries the caveat

### Edge Detection Architecture (COMPLETE — the only deployment model)
- Agent (`agent/`) is self-contained: supervises the detection pipeline (`agent/pipeline/`) as a restarting child process and answers live view with its embedded WebRTC stack (`agent/webrtcsignal/`). Live view serves every camera the backend placed on the box (`internal/supervisor/assignments.go` polls `GET /internal/assignments` with the device token every `AGENT_ASSIGNMENTS_INTERVAL`, default 30s, 304 when unchanged), plus optional `AGENT_CAMERAS` for local testing. A camera's RTSP pull opens only while someone is watching and closes 30s after the last viewer leaves, so the box holds one NVR session per camera (the pipeline's) most of the time. Each viewer gets its own frame buffer fed by that one pull. Live view asks for a quality: the video wall uses the NVR sub-stream, phone-sized screens default to it, and full screen uses the main stream. The agent derives the sub-stream URL with the same rules as the pipeline (`internal/supervisor/substream.go`, Hikvision `…01`→`…02`, Dahua/CP Plus `subtype=0`→`1`, Uniview `video1`→`video2`), keeps one pull per camera per quality, and falls back to the main stream for good when the sub-stream gives no video
- `assignment_version` is the assignments ETag: anything an edge box must act on (wizard camera, resolved RTSP URL, camera edit, setup approval, restore) calls `camera_placement.bump_assignment_version`, or boxes keep getting 304
- Persistent control WebSocket (`WS /api/agents/me/control`, device-token auth) carries merged agent+pipeline heartbeat and WebRTC signaling direct from agent to backend
- `backend/app/api/edge_uploads.py` — org-scoped signed GCS upload URLs for the pipeline sidecar (no service-account key on customer hardware)
- `backend/app/services/gemini_broker.py` + `backend/app/api/edge_credentials.py` — short-lived (≤30min) Vertex AI token broker, lazy + fail-safe
- `backend/app/core/dependencies.py::verify_worker_key` — dual-mode: accepts the legacy static `X-Worker-Key` OR a device-token Bearer
- `deploy/coturn/` — TURN fallback for live view when direct WebRTC P2P fails; TURN credentials wired into the browser's `RTCPeerConnection`
- Full design: `docs/superpowers/specs/2026-08-12-edge-detection-architecture-design.md`; implementation plan: `docs/superpowers/plans/2026-08-12-edge-detection-architecture.md`

### Guided Onboarding Wizard (COMPLETE except real-hardware validation)
- One customer-facing wizard at `/app/cameras/connect` driven entirely by server-derived state (`onboarding_status_service.py`) — see the Home-camera plugin section above for the state machine and endpoints
- Secure pairing: crypto-secure 6-digit code + QR claim link, opaque one-time claim token (never the device token) in the QR payload
- `scan_now` for on-demand LAN discovery instead of waiting out a fixed interval; NVR channel enumeration from one credential prompt, wired through to per-channel camera registration (`profile_token` threaded through `RegisterCameraRequest` → `ResolveJob` → the agent's ONVIF resolver, so a multi-channel NVR resolves the channel the customer actually picked, not just whichever profile happened to list first)
- `Camera.last_frame_at` gated on decoded frames, not just an opened stream — the "stream verified" wizard step catches a wrong NVR password instead of showing green on a stream that never produced video
- Notification delivery test (`POST /api/alerts/test`) and physical walk-test (`GET /api/agents/{agent_id}/walk-test`) as the wizard's final two checks before "protected"
- Plan: `docs/superpowers/plans/2026-08-20-guided-onboarding-wizard.md` — every task done except Task 9 (Docker packaging + a real walk-through on CP Plus/Hikvision/Dahua hardware), which needs physical devices this environment doesn't have

### Vendored Tracking & Zone Code (COMPLETE)
- `person_tracker.py`'s greedy-IoU tracker, `footfall.py`'s separate ad hoc IoU+proximity tracker, and `yolo_detector.py`'s ray-casting polygon test replaced by source vendored from `roboflow/supervision` (`ByteTrack`, `LineZone`, `PolygonZone`, `DetectionsSmoother`) under `agent/pipeline/sv_vendor/` — not a `pip install supervision` dependency, to avoid its `opencv-python`/`matplotlib` deps conflicting with/bloating the pinned `opencv-python-headless` ARM edge-box build. Only new dependency: `scipy`
- Two independent `ByteTrack` instances (pose tracking and footfall tracking consume different detection sources, never merged); both feed a `DetectionsSmoother` before anything downstream reads them
- `PolygonZone`'s default anchor (`BOTTOM_CENTER`) was overridden to `CENTER` to preserve the exact prior intrusion-detection behavior — the old ray-casting test used box-center, not feet; switching to feet-based zone membership would be a real product decision, not a side effect of a library swap
- Verified end-to-end against a real running RTSP stream (local `mediamtx` + a looped synthetic clip, no NVR hardware available) — found and fixed a real, unrelated bug along the way: `WorkerSupervisor._load_camera_configs()` (the local `cameras.json` cold-start fallback) never passed `counting_lines`/`step_sequence` into `CameraConfig`, silently losing footfall/step-sequence config for any agent that fell back to its local file
- Plan: `docs/superpowers/plans/2026-08-21-supervision-tracking-refactor.md`

### Rust on the edge box (`agent/pipeline/nwframe/`, optional, Python kept as fallback)
- One PyO3 extension (maturin, abi3 ≥3.10) with every hot stage. Without the wheel, or with the switches off, the Python code runs exactly as before; tests cover both ways (`tests/test_rust_stages.py` runs each stage both ways and compares)
- **Per-frame loop** (`FRAME_LOOP` = `auto` | `rust` | `python`, `frame_source.py`): its own thread per camera reads FFmpeg's raw BGR24 and runs motion (agrees with OpenCV on 98.3–100% of frames), the sampler + duplicate check and the clip ring. The ring keeps only the 6 s a clip needs, as YUV 4:2:0 (`CLIP_FORMAT=yuv420p`) or JPEG (`CLIP_FORMAT=jpeg`). The Python loop holds 30 s of raw frames, ~800 MB a camera. Each camera's frame source waits on its own thread, never in asyncio's shared pool
- **Per-sample stages** (`RUST_STAGES` = `auto` | `off`, `nwaccel.py`):
  - **YOLO detect + pose**: one shared onnxruntime engine per model, loaded from the `onnxruntime` wheel's own shared library (`ort` crate, `load-dynamic`). Letterbox, decode, pose NMS and the pose/person-down rules run in Rust. All models share one intra-op thread pool and run one at a time (two all-core pools at once oversubscribe the CPU). Pool threads don't spin (`NWFRAME_ORT_SPIN=1` turns spinning back on). Requests from several cameras are batched (`YOLO_MAX_BATCH`, 8); `models/*.onnx` were made batch-dynamic with `tools/dynamic_batch.py` (batch-1 output unchanged)
  - **Tracking**: ByteTrack (Kalman + Hungarian), the 3-frame smoother, LineZone, PolygonZone and the point-in-polygon test, ported line for line from `sv_vendor/`
  - **Snapshot / live frame**: boxes and labels drawn in Rust, then WebP (libwebp) or JPEG
  - **Re-ID**: the stripes-v2 vector
- **Parity on six recorded CCTV clips** (`tools/rust_parity.py`, 1,280 detections): YOLO and pose boxes 100% identical (confidence within 1e-4), pose labels 100%, tracker ids and footfall counts identical on every frame, re-ID cosine ≥ 0.9986 against Python
- **Stress** (`tools/frame_loop_bench.py stress --full`: worker-zone CCTV replayed in real time per camera; every stage on a sample: YOLO, footfall, occupancy, pose + tracker + person-down, re-ID, live WebP; 4-core x86):

  | Cameras | Python | Rust |
  |---|---|---|
  | 1 | 1.42 cores, 1.2 GB | 0.61 cores, 0.5 GB |
  | 4 | 3.94 cores, kept only 39% of frames | 2.26 cores, every frame kept |
  | 8 | 3.93 cores, kept only 24% of frames | 2.85 cores, every frame kept |
  | 16 | not run (out of RAM) | 3.03 cores, 3.0 GB, every frame kept |

  YOLO only, 8 cameras: Python 3.71 cores, 6.9 GB, kept 85% of frames, p99 loop lag 110 ms; Rust 2.18 cores, 1.6 GB, every frame kept, 4.7 ms. With YOLO and pose loaded together, the shared engine does 21–24 samples/s; Python does 10.7 with one camera and 19.2 with eight. With one camera, Python's onnxruntime calls were no slower; the gain is the frame loop, memory and contention between cameras
- **Where models run**: `INFERENCE_PROVIDER` = `cpu` (default) | `auto` | `cuda` | `openvino` | `coreml` | `directml` | `xnnpack`; a provider the onnxruntime build or the machine lacks falls back to CPU and the engine logs why. OpenVINO measured on this x86: same boxes as CPU, 60 ms vs 53 ms. `YOLO_PRECISION=int8` loads `<model>.int8.onnx` from `tools/quantize_int8.py` (QOperator, detection head kept FP32, checks recall vs FP32 and deletes a file under `--min-recall`); on x86 with VNNI it was slower than FP32 (41 vs 34 ms, recall 0.94), so FP32 stays the default — measure on the board first
- **ONNX re-ID on the engine**: `nwframe.Embedder` runs a `REID_MODEL_PATH` model batched per event on the shared pool (youtu: cosine ≥ 0.999 vs OpenCV, 20.7 ms vs 40.1 ms a crop)
- **Hardware decode** (`hw_decode.py`, `HW_DECODE` = `auto` | `off` | `vaapi` | `qsv` | `cuda` | `v4l2m2m` | `videotoolbox` | `d3d11va`): `auto` takes the first decoder this FFmpeg lists and this machine has the device for; one that gives no frames is dropped for that camera (FFmpeg restarts in software), and the heartbeat reports each camera's `decoder`. Docker: `--device /dev/dri` or `/dev/video10`
- **`nwpipe`** (`agent/pipeline/nwpipe/`): the whole pipeline as one native binary, no Python. Same env vars, backend calls, outbox files (a box can switch either way and keep its backlog), heartbeat fields (plus `pipeline: nwpipe`). Ports supervisor, camera worker, FFmpeg/sub-stream/decoder fallback, YOLO gate + decide, pose tracks, step sequences, person down, occupancy/crowd, footfall, Gemini (Vertex REST with the broker token; the static key only without a device token) + OpenAI router with breakers and usage, event packaging, outbox + staged delivery, latest frame, setup jobs, capacity, cameras.json. Loads onnxruntime from `ORT_DYLIB_PATH`, `bin/lib/`, beside the binary, or the pipeline venv's wheel. The Go agent picks the pipeline with `AGENT_PIPELINE` = `auto` (nwpipe when `<pipeline>/bin/nwpipe` exists, override with `AGENT_NWPIPE`) | `rust` | `python`; a missing one falls back to the other. Same events as Python on the same stream (15 vs 15 over 45 s); same CPU and RAM per camera (0.94 vs 0.97 cores incl. FFmpeg, ~600 MB, mostly the two models), because the Python path already ran its hot stages in nwframe: the gain is no Python runtime on the box
- Built in the pipeline Dockerfile (Rust stage; `bin/nwpipe` in the image) and in CI (`cargo test` for nwframe and nwpipe; pytest with and without the module)

### Agentic Camera Setup (COMPLETE)
- Operator selects a batch of cameras (max 50); backend enqueues one setup job
  per camera onto that camera's own agent's Redis list
- The **Python pipeline** (not the Go agent) drains the jobs: samples 10 frames
  over 3 minutes, makes one structured Gemini Vision call, posts back a proposal
- Backend validates the proposal and clusters the batch by a closed `scene_type`
  enum; low-confidence, invalid, or `other` proposals go to "Needs your input"
  and can never be bulk-approved
- Approval is the ONLY path that writes camera config. `suggested_alert` is
  stored in the proposal and shown in the UI, but approval never writes an
  alert rule — alert rules remain a separate, per-camera confirmation step
- Camera adjacency is deliberately NOT proposed — it is not visible in frames.
  The flow prompts the operator to draw it on `/map` after a batch is approved
- Design: `docs/superpowers/specs/2026-08-18-agentic-camera-setup-design.md`

## What's Left

Everything below is genuinely not built. Completed work is in the status
section above and is not repeated here.

### Known gaps in shipped features
- **No end-to-end test against a real camera** (CP Plus RTSP → pipeline → backend → frontend). This is Task 9 of the guided-onboarding-wizard plan — single Docker image packaging the agent + pipeline sidecar, then a timed walk-through on real CP Plus/Hikvision/Dahua hardware. Still the highest-value pre-pilot check
- **Production must connect as an ordinary Postgres role** for RLS to do anything (see Closed below). Vercel/Cloud Run `POSTGRES_URL` still has to be switched to such a role by someone with owner access
- **Person-down and crowd alerts are unvalidated heuristics** (see Closed below). Do not sell them as certified fall detection or a people counter
- **Re-identification thresholds are measured on public CCTV clips, not a customer site**: re-run `tools/footage_eval.py` on pilot footage (and on any other ONNX model) and set the `REID_*` thresholds from it; check the region's privacy rules before an org turns it on. stripes-v2 is weak at telling people apart (15/28 against a decoy): sites that rely on journeys should put an ONNX re-ID model on the box

### Closed 2026-12 (for context)
- **Commit before the response**: every `Depends(get_db)` is `Depends(get_db, scope="function")` (FastAPI ≥ 0.121), so the commit runs before the response is sent; `tests/core/test_db_commit_scope.py` walks every route and checks the order
- **Agent on a customer's own PC**: `agent/internal/power` holds a sleep inhibitor while the agent runs (`systemd-inhibit`, `caffeinate`, `SetThreadExecutionState`; `AGENT_PREVENT_SLEEP=off` allows sleep) and sends `power` notices on the control socket: asleep (logind `PrepareForSleep`, Linux), awake with how long it slept (wall vs monotonic clock gap, every OS), off on shutdown. Backend `agents.power_state` / `last_sleep_*`; `/fleet` shows asleep / switched off; the coverage alert names it. Installers in `agent/install/` (Linux systemd + `--ignore-lid`, macOS launchd + `--no-sleep`, Windows scheduled task + `-NoSleep`; `--nwpipe` / `-Nwpipe` add the native pipeline). Not run on a real Mac/Windows machine or a real suspend yet
- Setup runs charge the org/site daily AI budget at dispatch (`start_setup_run`, 429 when spent)
- Suggested alerts can be created per approved camera: `POST /api/setup-proposals/{id}/apply-alert` (conditions re-validated from the proposal, recipients from the operator; approval still never writes a rule)
- Scheduled digests also run per site for orgs with 2+ sites (dashboard-only; the org-wide run still messages WhatsApp)
- Edge vision usage is measured: the pipeline drains provider-reported tokens per camera into each heartbeat (`ai_usage`), stored in `edge_ai_usage`, shown on `/app/usage` ("Camera AI on edge boxes")
- Cameras no edge box can reach are flagged: `CameraResponse.analysed` / `agent_id`, "Not analysed" in the camera UI
- **Shadow mode for alert rules**: `alert_rules.mode` = `live` (default) or `shadow`. A shadow rule matches and writes `alert_history` rows with status `shadow` but never delivers or escalates (the dispatcher drains only `queued`; escalation selects only live rules). `/api/alerts/rules` returns `shadow_matches_7d`; `/api/alerts/history` hides shadow rows unless `include_shadow=true`. UI: "Test silently first" on create, "Go live" on the rule
- **Postgres row-level security** as the backstop under the endpoint filters (`app/core/rls.py`, migration `e3c5d7f9a1b2`). FORCE RLS + one `tenant_isolation` policy on 13 tenant tables keyed by `app.org_id`; `events`/`cameras`/`sites` also by `app.site_ids`. `get_current_user` calls `apply_tenant_scope`, and an `after_begin` listener re-applies the transaction-local settings after any commit. Unset settings allow every row (super admin, `/internal`, scheduler, dispatcher), so those paths keep their own filters. **The app must connect as an ordinary Postgres role — superusers and BYPASSRLS roles skip every policy.** Not covered: `users`, `agents`, `agent_pair_codes`, `device_provisions`, `audit_log`, and the nullable-org tables `ai_usage`, `chat_messages`
- **Operations numbers** (`GET /api/metrics/ops`, top of `/app/usage`): event→alert p50/p95 (box detection time → `alert_history.delivered_at`, first notification only, live rows), false-alarm rate per rule (events marked `rejected` / events reviewed, over events the rule matched including shadow), and box CPU/RAM per camera (the pipeline sends whole-box `system` load from `/proc` in each heartbeat; latest value only, no history). Org- and site-scoped
- **Open WebSockets re-check every 60s**: the dashboard feed (`/ws/events`) re-validates its session without counting as activity (`validate_session(touch=False)`) and closes 4001 on logout/expiry (the client stops reconnecting) or 4003 when site access changed (the client reconnects with the new scope). The box's control socket re-checks its device token and closes 4401 when it is revoked
- **Gemini confirms before a call or siren** (`app/services/alert_verification.py`): before the dispatcher delivers a channel in `ALERT_VERIFY_CHANNELS` (default `call,siren`), an event YOLO produced (not a Gemini/OpenAI one) gets one Gemini check on its snapshot cropped to its boxes, charged to the org/site AI budget (`ALERT_VERIFY_COST_USD`). "No" marks those rows `suppressed` (no retry, no escalation trigger); SMS/WhatsApp/email still go. No key, no snapshot, budget spent, timeout or bad answer = `unverified` and the alert goes out. Verdict stored once per event in `events.verification` / `verification_reason`, shown on the event page
- **Template severities by type**: typed alert templates use `min_severity: low` and key off the event type, so changing YOLO's fixed severities no longer silently changes which templates fire
- **Vision prices re-priced at read time**: `app/services/vision_pricing.py`; `/api/settings/usage` groups edge usage by model, prices tokens with today's table and returns `unpriced_models` (warned on `/app/usage`) instead of trusting the stored `cost_usd`
- **Setup runs and the call/siren check are metered from real tokens**: both still charge a flat estimate up front (the budget gate), then `ai_spend.record_measured` writes an `edge_ai_usage` row (`gemini-setup` / `gemini-verify`) and trues the Redis budget up or down (`SpendTracker.adjust`). An unpriced model keeps the estimate
- **RLS coverage widened** (migration `d8e0f2a4b6c8`): `users`, `agents`, `ai_usage`, `chat_messages`, `occupancy_counts` by org; `audit_log` is admin-only (tenant-scoped sessions can neither read nor write it; both writers run unscoped). `agent_pair_codes` and `device_provisions` stay uncovered on purpose: claiming moves a row across orgs. Invite catches the unique violation, since RLS hides other orgs' usernames from the pre-check
- **Full-text event search**: `events.search_vector` (generated tsvector over type, description, resolution note; GIN `ix_events_search_vector`), queried with `websearch_to_tsquery` (stemming, quotes, `OR`, `-word`). Debounced box on `/app/activity`
- **Analytics** (`GET /api/analytics?days=&site_id=`, `/app/analytics`): events per day by type, time of day in the org timezone, severities, busiest cameras, false-alarm rate, footfall and occupancy (both labelled estimates). Org- and site-scoped
- **Loading skeletons and error boundaries** on every legacy route segment (`loading.tsx` + `error.tsx`) and `/app`, plus inline `QueryError` on the data pages
- **Person down (unvalidated)**: `agent/pipeline/person_down.py`. A pose-tracked person whose box is wider than tall with a tilted torso for `PERSON_DOWN_SECONDS` (10s, ≥3 samples) raises one `person_down` (high) per spell. A heuristic, not a fall detector: someone lying on a bench fires it, a fall behind a counter doesn't
- **Crowd / occupancy (estimates)**: `agent/pipeline/occupancy.py` counts YOLO people per zone and per frame; peak/mean per heartbeat go to `occupancy_counts` (`GET /api/fleet/sites/{id}/occupancy`, `estimate: true`). A zone's `max_people` (Zones editor) raises `crowd_spike` after 2 samples over, 5-min cooldown. Edge-only types never reach the vision prompt or block the YOLO fast path
- **Fractional zones fixed**: the Zones editor saves 0–1 points but the pipeline compared them with pixel boxes (and `PolygonZone` raised on every frame with a person). `models.scale_zones` converts per frame size in `camera_worker`
- **Unplaced cameras after a migration**: `python -m scripts.place_unplaced` re-runs placement for every org with `agent_id IS NULL` cameras and prints what is still unplaced; `deploy.yml`'s migrate job runs it after `alembic upgrade head`
- **Tunable knobs**: `JOURNEY_WINDOW_MINUTES` (10), `JOURNEY_MAX_CHAIN` (5), `SETUP_FRAME_COUNT` (10), `SETUP_OBSERVE_SECONDS` (180). Defaults are still guesses until tuned on real sites
- **Replay regression set**: `GET /api/events/regression-set?days=&hard_only=` exports operator-labelled events as manifest lines (`image`, `clip`, `lighting` day/night by site time, `truth` from feedback, `rois`, `hard` = false alarm, reclassified, or Gemini check disagreed). Export only; retention unchanged
- **Footfall crashed on numpy 2.x**: the vendored `cross_product` called `np.cross` on 2-element vectors, which numpy 2 no longer accepts, so the Python footfall path raised on every update. Now written out by hand (`sv_vendor/cross_product.py`)
- **Foveation Phase 0**: `agent/pipeline/foveate.py` (warp with exact inverse, uniform, crop, fixation choice) and `agent/pipeline/tools/foveation_eval.py` (four arms at matched pixel budget, night-footage decision gate; reads the regression-set export directly). Not wired into the pipeline

### Chat controller + task agents (2026-12)
- **The assistant is the controller** (`app/services/assistant/`): reads plus proposals for alert rules (shadow by default), camera map links, signed-webhook connections, rule changes, claiming boxes by pairing code, moving a box to a site, LAN scans, pinning a camera to a box, setup runs and task agents. Nothing changes until a person confirms the card; the summary is templated server-side, never model-written. `proposals.risk` (high = second click), `payload_digest` re-checked at apply (409 if changed). Guardrails (`guardrails.py`): 5 rounds, 10 tool calls, 30 s, 5 proposals a turn, an identical call refused after 2, results sanitised/capped and marked untrusted, 20 messages a minute and 25 pending cards per user, 10 box claims an hour. Tools carry a minimum role
- **Task agents** (`agent/pipeline/nwagent/`, Rust, PyO3 with `--features python`): a declarative spec (sources, skills, zones, lines, calibration, rules over presence / absence / zone / line_cross / missing_with / proximity / speed / pose / audio / sensor / count_rate / schedule / event / fuse / compare / all / any / not, budget) is validated and compiled into a hashed plan; the engine runs it over observations with cooldowns, an hourly cap and a daily verify budget. One crate everywhere: the backend compiles with it (`app/services/agent_specs.py`, `/api/agent-specs`, tables `agent_specs` / `agent_deployments`, RLS), nwpipe runs it natively and the Python pipeline through `nwagent.Host` (`task_agents.py`). An agent runs on the one box analysing all its cameras (else `split` / `unplaced`); plans ride `/internal/assignments` as `agents`, the box re-checks the hash, and reports `agents` (running / error, emitted, muted) in its heartbeat. Events carry `metadata_extra.agent_spec_id` / `rule_id` / `plan_hash`; a shadow agent's events are stored with `agent_shadow: true` and never alert. The backend image builds the wheel (`docker build --build-context nwagent=../agent/pipeline/nwagent`); without it `/api/agent-specs` answers 503
- **Demand-driven scheduler**: a box runs a skill on a camera only while a placed agent needs it (`AgentHost::demand`: skills, classes, prompts, min_fps, record window); sampling rates are raised to the agents' `min_fps` (`FrameLoop::set_rates`), pose runs when an agent reads pose, an every-class tracker when one needs tracks
- **New skills** (`nwframe/src/skills.rs`, on the shared engine, Python as `nwframe.PlateReader` / `OpenVocab` / `SceneEmbedder`): `plate_ocr` (optional plate detector + fixed-slot recogniser; `tools/plate_ocr_wrap.py` adapts fast-plate-ocr exports; spec `{plate: {list, mode: on_list|off_list|any}}`), `open_vocab` (YOLO-World baked vocabulary, `tools/open_vocab_export.py`; any non-COCO class in a spec needs it), `scene_embed` (CLIP image encoder + prompt vectors computed off the box, `tools/scene_prompts.py`; spec `{scene: {prompt, min_score}}`). Each is off until its model path is set (`PLATE_OCR_MODEL_PATH`, `PLATE_DETECT_MODEL_PATH`, `OPEN_VOCAB_MODEL_PATH` + `OPEN_VOCAB_CLASSES`, `SCENE_MODEL_PATH` + `SCENE_PROMPTS_PATH`); a plan needing a missing one still runs and its heartbeat report carries a `warning`, shown as the deployment's `last_error`
- **Escalation broker** (`nwpipe/src/broker.rs`, `escalation_broker.py`): a rule's `verify` question reaches a cloud model only through it: verdict cache per agent/rule/camera/subjects (`VERIFY_CACHE_SECONDS`, 120), token buckets (`VERIFY_PER_MINUTE` per box, a quarter per agent), subjects' crops in a grid plus the whole frame, the vision router's provider cascade, tokens metered into the camera's `ai_usage`. "no" drops the event; anything unclear keeps it as `verification.answer: unverified`
- **Segment recorder** (`nwpipe/src/recorder.rs`, `segment_recorder.py`): `SEGMENT_RECORDER` = `demand` (default: only while an agent on the camera has a `record` window over 6 s) | `on` | `off`. Stream-copied MPEG-TS segments under `$NIGHTWATCH_STATE_DIR/segments/<camera>`, pruned by `SEGMENT_KEEP_MINUTES` / `SEGMENT_MAX_MB`, deleted when turned off. Kept on the box only; the event clip is cut from it (`-c copy`) and goes through the outbox like any clip
- **Audio, sensors, shared clock** (task-agent inputs, read only while a placed agent names the source): audio (`nwpipe/src/audio.rs`, `edge_inputs.py`, DSP in `nwframe/src/audio.rs`) is a camera's own stream or a node-local mic in `AUDIO_SOURCES` (`{"mic-gate": "alsa:hw:1,0"}`), decoded by FFmpeg to 16 kHz mono, analysed every 0.48 s on the box (level dBFS, onset) and, with `AUDIO_MODEL_PATH` + `AUDIO_CLASSES` (YAMNet-style log-mel [N,1,96,64] model, class map CSV/JSON), classified (`AUDIO_MIN_SCORE`); never recorded or uploaded. Sensors (`nwpipe/src/sensors.rs`, `edge_inputs.py`): `SENSORS` JSON list of `mqtt` (3.1.1 QoS 0, JSON pointers), `modbus` (TCP, holding/input registers u16/i16/u32/i32/f32 × scale), `http` (JSON poll) and `serial` (lines of `k=v` or JSON). Each reading is one observation; events are queued for a camera of the agent and packaged there, so `fuse` can require a sound, a sensor value and a sighting within `within_ms`. Clock (`nwpipe/src/clock.rs`): `PTP_DEVICE` (PTP hardware clock, `PTP_UTC_OFFSET_S`, default 37) or an NTP-style exchange with the backend (`GET /internal/time`, best of the last 8), reported as `clock` in the heartbeat; observations carry that time. Specs with no camera need `node_id`
- **Pure-Rust RTSP** (`nwpipe/src/rtsp.rs`, `RTSP_CLIENT=retina`; default `ffmpeg`): the RTSP session and RTP/H.264/H.265 depacketising run in Rust (`retina`), credentials stay off FFmpeg's command line, FFmpeg only decodes Annex-B from stdin. Tested against a mediamtx stream (`NWPIPE_TEST_RTSP=rtsp://...` enables the live tests). nwpipe only; the Python pipeline and the segment recorder keep FFmpeg's RTSP client
- **Rust agent** (`agent/nwnode`, binary `nightwatch-node`): the Go agent ported to one Rust binary — pairing (device-initiated code + QR banner and LAN page, `AGENT_PAIR_CODE`, `AGENT_DEVICE_TOKEN`, legacy `localui`), ONVIF discovery + resolve jobs + NVR channel enumeration, the control WebSocket (heartbeat notices, `signal_offer` → `signal_answer`, `scan_now`, `edge_output`, `resolve_channels`), assignments polling, on-demand RTSP pulls (`retina`, sub-stream with main fallback, 30 s linger), WebRTC live view (webrtc-rs, H.264, `AGENT_ICE_SERVERS`, 6 viewers), sleep inhibitor + power notices (logind on Linux), pipeline choice and supervision (`AGENT_PIPELINE`). Same env vars, state files (`token.json`, `device_id`, `agent.key`) and backend calls as the Go agent, so a box switches either way without re-pairing. Installers: `--rust`. Tests: `cargo test --release` (a loopback browser peer receives the video; `NWNODE_TEST_RTSP=rtsp://...` pulls a live stream). The Go agent stays the default

### Not built
- **Foveated sampling wired into the Gemini escalation path.** Phase 0 tooling exists (see Closed) but the gate in `docs/superpowers/specs/2026-08-20-foveated-sampling-design.md` has not been run: it needs labelled night footage and a Gemini key. Do not wire `foveate.py` into `camera_worker.py` before the gate says `proceed`; if crop wins, delete the warp instead

### Operational follow-ups
- After migrating a production database, read the `place_unplaced` output in the migrate job: any camera still unplaced has no online box at its site and is analysed by nobody
- Tune `JOURNEY_WINDOW_MINUTES` / `JOURNEY_MAX_CHAIN` against real site data; both are starting guesses
- Tune `SETUP_FRAME_COUNT` / `SETUP_OBSERVE_SECONDS` against real footage
- Validate person-down and crowd alerts on real footage (use shadow-mode rules and the regression-set export) before customers rely on them
- Run the foveation Phase 0 gate once labelled night footage exists

## Monorepo Structure
```
Vision/
├── AGENTS.md            ← you are here
├── CLAUDE.md            # mirror of AGENTS.md for Claude Code
├── MASTER_PLAN.md       # Full architecture plan
├── MVP_PLAN.md          # Cloud SaaS MVP spec
├── plans/               # Detailed plans per service
├── docs/superpowers/specs/  # Design specs (brainstorm output)
├── backend/             # FastAPI API server (+ digest service, action queue)
├── frontend/            # Next.js web dashboard
├── agent/               # Go edge box (+ agent/pipeline/ Python detection sidecar)
├── deploy/coturn/       # TURN for live view NAT traversal
└── terraform/           # GCP infra (backend, bucket, secrets)
```

## Cross-Service Rules

### Auth Contract
- Auth is username + password (NOT email)
- Backend issues AES-256-GCM encrypted opaque tokens (NOT JWT)
- Frontend stores token in localStorage, sends as `Authorization: Bearer <token>`
- Static `X-Worker-Key` is still accepted on `/internal/*` (legacy; no shipped component uses it now)
- Agent authenticates via long-lived device token bound to its pubkey, scoped to one `org_id`. `/internal/*` routes accept this device-token Bearer in addition to the legacy `X-Worker-Key` (dual-mode, additive — see `backend/app/core/dependencies.py::verify_worker_key`)
- The agent's pipeline sidecar (`agent/pipeline/`) reuses the same device token for its own backend calls (events, GCS upload URLs, Gemini token broker) — no separate secret
- Backend brokers short-lived (≤30min) Vertex AI tokens to device-token-authenticated edge boxes instead of shipping a static Gemini key to customer hardware (`POST /api/edge/gemini-token`)
- `/internal/events` and `/internal/heartbeat` reject any `camera_id` outside the calling agent's `org_id` (heartbeat also outside its `agent_id`)
- super_admin belongs to its own organisation (`nightwatch-hq`, seeded on boot) so the "my org" surfaces — settings, sites, team, cameras, digests — work for them and they have somewhere to keep their own test hardware. It still sees all data across all orgs: **every org-filter bypass keys off `role == "super_admin"`, never off `org_id` being null.** Do not reintroduce `org_id is None` as a super-admin test
- Endpoints that let a super admin act on another org (`POST /api/sites?org_id=`, pair codes, device claim) still accept an explicit `org_id`; omitting it now falls back to the super admin's own org rather than returning 400

### API Contract
- Backend runs on port 8080
- Frontend calls backend at `NEXT_PUBLIC_API_URL` (default: `http://localhost:8080`)
- The pipeline sidecar calls backend at `BACKEND_URL` and uses `/internal/events` (POST) and `/internal/heartbeat` (POST)
- All client-facing routes under `/api/`
- Edge versioning (`backend/app/core/edge_protocol.py`): every box call carries `X-Nightwatch-Protocol` (Go `internal/protocol`, pipeline `api_client.py`); the backend accepts its version and the one before (no header = 0) and answers 426 / WebSocket close 4426 otherwise. Event payloads carry `schema_version` on their own (they can sit in the outbox across an upgrade); the outbox keeps events on 426. Rules carry `alert_rules.schema_version`. Breaking change = raise the constant, keep handling the old shape, raise the floor last
- All responses are JSON

### Data Flow
```
# Camera: self-contained edge box, direct to backend, nothing in between
NVR ──RTSP (LAN)──► Agent (Go) ──spawns──► pipeline sidecar (agent/pipeline/, Python)
                        │                       │
                        │            FFmpeg → motion gate → YOLO → Gemini/OpenAI (only if needed) → event packaging → disk outbox
                        │              (Gemini/GCS creds brokered from Backend, OpenAI called via Backend,
                        │               device-token authenticated — no static secrets on device)
                        │                       │
                        │                       ▼
                        │                  Backend (events, uploads, heartbeat) → DB/GCS → Alerts/WS → Frontend
                        │
                        └─ control WebSocket (heartbeat + WebRTC signaling), direct ──► Backend

# Live view (on demand only, default deployment)
Frontend requests view → Backend (verifies org/session, mints signed view request)
  → forwards over agent's control WebSocket → agent's embedded WebRTC stack answers directly
  → media negotiates browser ⇄ agent (STUN first, coturn TURN fallback). Backend/TURN never see media.

# Alert actions
Event ingested → rules matched → incident grouping (Redis SET NX, INCIDENT_WINDOW_SECONDS)
  → alert_history rows status=queued (Postgres) → action_dispatcher (FOR UPDATE SKIP LOCKED,
  exponential backoff) → WhatsApp / SMS / call (Twilio) / email / signed webhook / edge_output siren
  → messages carry a signed one-tap link (/a/<token>): Acknowledge, False alarm, Sound siren

# Digest (new)
Scheduler tick (per org, per slot, in org timezone)
  OR  POST /api/digests {start,end,...}
      → query events in window → compact (sample if >200) → Gemini text summary
      → persist digests row → render WhatsApp message + dashboard view

# Live view fallback chain (frontend)
WebRTC (edge box answers directly) → snapshot polling.
NEVER stream raw video through Backend or over the control WebSocket — media is
edge-box↔browser P2P/TURN; only event snapshots + 10s clips, escalated frames for
OpenAI, and small signaling messages ever reach cloud infra.
```

### Naming Conventions
- Database tables: snake_case plural (`alert_rules`, `events`)
- API endpoints: kebab-style paths (`/api/auth/login`, `/api/alerts/rules`)
- Python: snake_case functions/variables, PascalCase classes
- TypeScript: camelCase functions/variables, PascalCase components/interfaces
- Env vars: UPPER_SNAKE_CASE

### Security Principles
- Zero plaintext secrets in code — always environment variables
- All camera credentials in config files, never in database directly
- Video NEVER leaves customer premises to cloud compute — only event snapshots + 10s clips go to cloud storage. Motion/YOLO-escalated frames go straight from the pipeline sidecar to Vertex (Gemini); when OpenAI is used they pass through Backend's `/api/edge/vision/openai` because the OpenAI key cannot live on the box. Single frames only, never a stream. With re-identification on, each event also carries one small appearance vector per person (clothing description, no face, no image).
- No standing static secrets on customer-owned hardware — edge boxes get short-lived, device-token-brokered credentials (Vertex AI tokens, signed GCS upload URLs) instead of a service-account key or static Gemini key
- Multi-tenant isolation: every query filters by org_id (except super_admin)
- Rate limiting on all public endpoints (Redis-backed)
- Session-bound tokens (IP + User-Agent) — stolen tokens don't work from other devices

### Development Workflow
- Each service runs independently (docker compose for deps only)
- Backend needs: PostgreSQL + Redis (docker compose up db redis)
- Pipeline needs: FFmpeg + a paired device token (or cameras.json for local testing)
- Frontend needs: Node.js 20+ (npm run dev)
- Always run `npm run build` for frontend before considering work done
- Always verify backend imports with `python3 -c "from app.main import app"`

### What NOT To Do
- Don't add email-based auth — we use username only
- Don't use JWT anywhere — sessions are server-side Redis
- Don't stream video to cloud — only events leave the edge box
- Don't hard-code a colour in the dashboard: use a `--tk-*` token (or add one with both a dark and a light value) so both themes keep working
- Don't add ORM raw queries — SQLAlchemy models only
- Don't hardcode IPs, ports, or credentials
- Don't add features not in MVP_PLAN.md without explicit instruction
- Don't add HLS or raw RTSP republishing to the live view.
- Live view priority order: (1) WebRTC — the agent answers over its control WebSocket (`POST /api/cameras/{id}/webrtc-offer`, 503 when the box is offline); (2) snapshot polling. Don't reintroduce MJPEG or a relay hop. coturn (`deploy/coturn/`) is deployed as an already-approved, explicit exception for edge-box NAT traversal — don't stand up additional TURN infra beyond that without explicit instruction.
- Don't bring back a cloud worker or relay. New camera/agent features go on the edge box, talking directly to backend.
