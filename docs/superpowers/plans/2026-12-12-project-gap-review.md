# Nightwatch — Project Gap Review & Remediation Plan

Date: 2026-12-12. Scope: local source, deployment configuration, documentation. No project source was modified and no production services were contacted.

This document combines (a) an external gap review, (b) a line-by-line verification of that review against the code, and (c) additional gaps found during verification. Security and delivery gaps should be resolved before a customer pilot; new detection features are lower priority.

---

## Part A — Review findings (verified)

| # | Finding | Severity | Verdict |
|---|---|---|---|
| A1 | Agent tokens can write events/heartbeats for other tenants | P1 | Confirmed |
| A2 | 4 Uvicorn workers incompatible with in-memory signaling/broadcast | P1 | Confirmed |
| A3 | APScheduler not declared → all scheduled jobs silently off | P1 | Confirmed |
| A4 | Offline buffering starts after uploads → detections lost | P1 | Confirmed |
| A5 | Deploy has no test/migration gate; `/health` is constant | P1 | Confirmed |
| A6 | Retried events not idempotent | P2 | Confirmed |
| A7 | Open WebSockets outlive revocation / permission changes | P2 | Confirmed |
| A8 | Local Docker builds can include `.env` | P2→P3 | Partially confirmed |

### A1 — Cross-tenant internal writes (P1)
- `backend/app/api/internal.py:35` (`/internal/events`) selects the camera by `Camera.id` only, then creates the Event under `camera.org_id`. The authenticated principal's `org_id`/`agent_id` (set in `backend/app/core/dependencies.py::verify_worker_key`) is never compared.
- `internal.py:203` (`/internal/heartbeat`) has the same omission before mutating status, `last_frame_at`, worker ID, and footfall buckets (`internal.py:239`).
- `/internal/assignments` (`internal.py:130`) already scopes by `agent.org_id` — the pattern to follow.
- **Action:** for `kind == "agent"` principals, require `camera.org_id == principal.org_id` and `camera.agent_id == principal.agent_id`; skip/reject otherwise. Add negative tests for a foreign-tenant camera and for another agent's camera in the same tenant.

### A2 — Process-local connection state vs. multi-worker deploy (P1)
- `backend/Dockerfile:12` runs `--workers 4`.
- `backend/app/api/agent_control.py` holds `_conns` and `_pending` in per-process dicts; `backend/app/ws/events.py` holds `connections` per process. No Redis pub/sub exists.
- Live-view signaling and event broadcasts fail whenever the request lands on a different worker/instance than the socket.
- **Action:** Redis pub/sub fan-out for events; route agent commands/signaling to the process that owns the agent socket (Redis channel per agent + reply channel). Short-term containment: `--workers 1`, single instance.

### A3 — Scheduler dependency missing (P1)
- `apscheduler` absent from `backend/requirements.txt`, `backend/pyproject.toml`, `backend/uv.lock`.
- `backend/app/services/digest/scheduler.py` swallows the `ImportError`; `backend/app/main.py:~120` gates digests, escalation sweep, fleet-health/failover sweep, and retention purge on it. App still imports and `/health` passes.
- **Action:** declare and pin APScheduler; log/expose job registration at startup; choose single scheduler ownership across replicas (leader lock in Redis or a dedicated scheduler process).

### A4 — Offline queue reached too late (P1)
- `agent/pipeline/event_packager.py` uploads snapshot then clip, then calls `ApiClient.post_event`. Only `post_event` (`agent/pipeline/api_client.py`) enqueues on failure. `gcs_uploader.py` raises on broker/GCS failure; `camera_worker.py` logs and continues.
- **Action:** persist detection + media + stable event ID locally first; replay upload and ingestion as independent stages; bounded disk usage; backlog size in heartbeat.

### A5 — No deploy gates; trivial health check (P1)
- `.github/workflows/deploy.yml` builds and deploys without pytest, `go test`, or `alembic upgrade`. Root docs claim migrations run as a Cloud Run job; the workflow does not.
- `backend/app/main.py` `/health` returns `{"status":"ok"}` unconditionally.
- Note: the frontend job runs `npm run build`, which runs Next.js lint by default — the review's "no lint" point is overstated.
- **Action:** CI workflow running backend tests (disposable `TEST_DATABASE_URL`), `go test ./...` for agent/relay, frontend typecheck/build; explicit migration step before rollout; split liveness (`/healthz`) from readiness (DB, Redis, schema head, scheduler).

### A6 — Event ingestion not idempotent (P2)
- `event_packager.py` creates a UUID for media paths but doesn't send it. `backend/app/schemas/event.py` has no client event ID; `internal.py` always inserts.
- **Action:** add `client_event_id` to payload and schema; unique `(org_id, client_event_id)`; on conflict return the existing event without re-running alert evaluation.

### A7 — Long-lived sockets not re-authorized (P2)
- `backend/app/ws/events.py` validates the session and loads site scope once, then loops on `receive_text()`.
- `agent_control.py` authenticates only on connect.
- **Action:** periodic session revalidation (e.g. every 60s) and/or Redis revocation channel that closes sockets on logout, force-logout, site-access change, device-token revocation; bounded connection lifetime.

### A8 — Docker build context (P3)
- `backend/Dockerfile` uses `COPY . .` with no `backend/.dockerignore`. The checked-out repo has no `backend/.env`, so CI-built images are not affected; locally built images may be.
- **Action:** add `backend/.dockerignore` (`.env*`, `.venv`, `__pycache__`, tests artifacts) or switch to explicit source COPY.

---

## Part B — Additional gaps found during verification

### B1 — Default secrets accepted at startup (P1)
- `backend/app/config.py`: `secret_key = "change-me"`, `worker_api_key = "change-me-worker-secret"`, `stream_token_secret = "change-me-stream-secret"`. No startup validation rejects them.
- If production boots without `WORKER_API_KEY`, the public default header grants full `/internal/*` access — combined with A1, unauthenticated cross-tenant event injection.
- **Action:** a pydantic validator that refuses `change-me*` values (and short secrets) unless `debug=True`.

### B2 — Alerts API ignores site scoping (P1)
- `backend/app/api/alerts.py` filters by `org_id` only; no `scope_to_sites` / `permitted_site_ids`. Violates the root `CLAUDE.md` rule that both halves are required.
- `GET /api/alerts/rules` and `GET /api/alerts/history` expose all org rules/alerts to site-restricted users.
- `POST /api/alerts/rules` accepts arbitrary `site_id` / `cameras` without validating they belong to the org and the user's permitted sites; PATCH/DELETE/restore also unscoped.
- **Action:** apply `permitted_site_ids` to all alert endpoints; validate `site_id` and `cameras` on create/update; add tests.

### B3 — Rate-limit client IP is spoofable (P1)
- `backend/app/core/rate_limit.py::_client_ip` trusts the first `X-Forwarded-For` value. Rotating the header bypasses the `POST /api/devices/claim` limit (10/min) over a 1M six-digit code space, enabling claim of another customer's waiting device; also weakens login limits.
- **Action:** trust `X-Forwarded-For` only from configured proxy hops (take the right-most untrusted entry); add per-code attempt limits on claim.

### B4 — Rate limiter fails open on Redis outage (P2)
- `rate_limit.py` `dispatch` calls `call_next` when Redis is unavailable.
- **Action:** fail closed for `/api/auth/login`, `/api/devices/claim`, `/api/devices/provision`; fail open elsewhere.

### B5 — Device token exposed by unauthenticated status endpoint (P2)
- `GET /api/devices/{device_id}/status` (`backend/app/api/devices.py`) requires no auth and returns `device_token` on every call after claim. `device_provisions.device_token` (`backend/app/models/device_provision.py:37`) is stored in plaintext.
- **Action:** return the token once (then null it out), require proof of the device's keypair (signed nonce) on the status poll, and store only a hash.

### B6 — Committed binary (P3)
- `agent/agent` is a 25 MB Mach-O arm64 executable tracked in git.
- **Action:** `git rm --cached agent/agent`, add to `.gitignore`.

### B7 — Non-constant-time worker key comparison (P3)
- `backend/app/core/dependencies.py:95` uses `==`.
- **Action:** `hmac.compare_digest`.

### B8 — Pipeline health never reported (P3)
- `backend/app/schemas/heartbeat.py` documents the pipeline-health field as deliberately unimplemented; the Go supervisor never populates it.
- **Action:** supervisor writes its health to a state file the Python pipeline includes in its heartbeat, or posts its own supplementary heartbeat.

---

## Part C — Product and validation gaps (from review, confirmed)

| Gap | Evidence | Completion criterion |
|---|---|---|
| No physical-camera pilot | Only `agent/pipeline/Dockerfile` exists; no combined agent+pipeline image; Task 9 of the onboarding-wizard plan open | Pair a real NVR; decode video; real event; alert delivered; live view via TURN; recovery from internet loss and reboot |
| Setup runs bypass AI budget | `backend/app/api/camera_setup.py` dispatches with no spend reservation | Reserve budget at dispatch, reconcile, show exhausted state |
| Suggested alerts never applied | `_apply` in `camera_setup.py` writes camera config only | Per-camera confirm-and-write alert rule flow |
| Scheduled digests org-wide | `backend/app/services/digest/scheduler.py` generates without site scope | Per-site scheduled digests for restricted users |
| Gemini usage not recorded | `agent/pipeline/gemini_client.py` discards `usage_metadata` | Record tokens/cost per camera/site/model |
| CI never builds agent/relay; no frontend tests | `deploy.yml` | Go build/test jobs incl. linux/arm64; at least smoke tests for frontend |
| Duplicate route trees | Top-level `frontend/src/app/{cameras,alerts,digests,...}` alongside `frontend/src/app/app/...` | Remove or redirect legacy routes |
| Stale backend docs | `backend/CLAUDE.md` says no rate limiting/Alembic and super-admin `org_id=None` | Update to match code and root `CLAUDE.md` |

---

## Remediation order

1. **A1 + B1** — scope internal writes to the authenticated agent; refuse default secrets at startup.
2. **B2** — site-scope the alerts API.
3. **B3 + B4 + B5** — fix rate-limit IP source, fail closed on auth/claim routes, stop re-serving plaintext device tokens.
4. **A3** — declare APScheduler; single scheduler ownership.
5. **A2** — Redis-backed fan-out and agent command routing (or `--workers 1` as containment).
6. **A4 + A6** — persist-first offline queue; idempotent ingestion.
7. **A5** — CI test/migration gates, readiness endpoint, agent/relay builds.
8. **A7, A8, B6, B7, B8** — socket revalidation, `.dockerignore`, remove binary, constant-time compare, pipeline health.
9. **Part C** — physical-camera pilot, then product gaps.
