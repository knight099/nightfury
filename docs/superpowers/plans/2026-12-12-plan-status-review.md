# Plan Status Review: What's Built, What to Build, What to Drop

Date: 2026-12-12. Checked against the code on `claude/blissful-mendel-2okmoi` (PR #10). `main` has not moved since the branch was cut.
Plans covered:
- `2026-12-12-simple-plan.md` (the plan we build from)
- `2026-12-12-design-lessons.md`
- `2026-12-12-project-gap-review.md`
- `nightwatch-layer3-implementation-plan.md`
- Camera-to-Books spec and plans
- Integrations-page spec
- `MASTER_PLAN.md` / `MVP_PLAN.md` (earlier and broader; superseded wherever they disagree with the simple plan)

## 1. Already built: the current code handles these

| Plan item | Where |
|---|---|
| Tenant checks on `/internal/events` and `/internal/heartbeat` (gap A1) | `app/api/internal.py::_principal_camera_filter` |
| Default and short secrets refused at boot (B1) | `app/config.py` validator |
| Alerts API scoped to the user's sites; rule targets validated (B2) | `app/api/alerts.py` |
| Rate-limit IP taken from trusted proxy hops; login/claim fail closed (B3, B4) | `app/core/rate_limit.py`, `TRUSTED_PROXY_HOPS` |
| Device token returned once, never re-served (B5) | `app/api/devices.py` |
| Constant-time worker-key compare (B7); committed binary removed (B6) | `dependencies.py`; `agent/agent` untracked |
| APScheduler declared, so scheduled jobs actually run (A3) | `pyproject.toml`, `requirements.txt` |
| `--workers 1` to contain process-local socket state (A2, short-term) | `backend/Dockerfile` |
| Postgres action queue in the same transaction as the event, with retry | `alert_history` status `queued`, `services/action_dispatcher.py` |
| Four actions: notify (WhatsApp/SMS/email), call, signed webhook, edge siren; "if not acknowledged, call" | rule `notify_contacts` + `escalation` |
| Incident grouping (one incident per zone per 2 min) | `alert_service._join_incident`, `INCIDENT_WINDOW_SECONDS=120` |
| Acknowledge · False alarm · Sound siren, on the dashboard and in messages | `/a/<token>` quick links |
| Shared YOLO per box; NVR sub-stream for detection; Gemini cost guard | pipeline |
| SSRF guard + per-rule webhook secret | `app/core/egress.py`, `alert_rules.webhook_secret` |
| relay/, worker/, MJPEG removed | step 5 |
| Factory templates + plain-English box | `/app/alerts` |
| OpenAI as second vision provider | `vision_router.py`, `/api/edge/vision/openai` |
| Shadow mode | `alert_rules.mode` |
| Postgres row-level security | `app/core/rls.py` |
| Gemini/OpenAI cost per camera (design lessons, metric 3) | `edge_ai_usage`, `/app/usage` |
| Setup-run metering, apply suggested alert, per-site digests, "Not analysed" flag | gap review, Part C |
| Soft delete + audit log (Layer 3 §6.3) | `SoftDeleteMixin`, `audit_log` |

## 2. Should build, in order

| # | What | Why | Size |
|---|---|---|---|
| 1 | ✅ **Done.** **Live view for cameras added in the wizard.** The Go agent takes its camera list only from the `AGENT_CAMERAS` env var (`cmd/agent/main.go::loadCamerasFromEnv`). `webrtcsignal/answer.go` refuses any camera not in that list. Cameras added through the wizard reach the pipeline through `/internal/assignments`, but never reach the Go agent. **Fix:** the agent reads `/internal/assignments` with its device token, and pulls a camera's stream only while someone is watching. | Live view fails for every camera onboarded the normal way | M |
| 2 | ✅ **Done (pull on demand).** **One stream pull per camera, not two.** Today the Go supervisor and the pipeline's FFmpeg each hold an RTSP session open 24/7 per camera, and many NVRs cap concurrent sessions. Pulling only while someone watches (item 1) cuts this to one pull most of the time. Evaluating go2rtc is optional. | NVR session limits; customer-visible failures | covered by 1 |
| 3 | ✅ **Done** (`agent/pipeline/event_outbox.py`; outbox under `NIGHTWATCH_STATE_DIR`, bounded at 2 GiB / 10k events, clips shed first; backlog in heartbeat `event_backlog` and on `/fleet`). **Persist-first offline queue on the edge** (gap A4). Save the detection, media and a stable event ID locally, then upload and post as separate retried steps. Report the backlog size in the heartbeat. | Internet drops currently lose detections | M |
| 4 | ✅ **Done** (`events.client_event_id`, partial unique index, migration `f4a6b8c0d2e3`; a retry returns `duplicate: true` with no alert run). **Idempotent event ingestion** (A6). Add a `client_event_id`, unique on `(org_id, client_event_id)`; on a retry, return the existing event and don't run alerts again. | Retries create duplicate events and alerts; needed by 3 | S |
| 5 | ✅ **Done** (`.github/workflows/ci.yml`, called by `deploy.yml` before any deploy; migration Cloud Run job; `/readyz` checks DB, Redis and schema head). **CI gates + readiness check** (A5). Run pytest (with a disposable DB), `go test ./...` (incl. linux/arm64 build) and `npm run build` before deploy. Add a migration step. Add `/readyz` that checks DB, Redis and schema head (`/health` is still a constant `ok`). | Nothing stops a broken deploy today | S |
| 6 | ✅ **Done** (60s re-check on `/ws/events` and the control socket; 4001 / 4003 / 4401). **Re-check long-lived sockets** (A7). Revalidate the dashboard WebSocket session every ~60s, and drop agent control sockets when their device token is revoked. | A logged-out or removed user keeps receiving live events | S |
| 7 | ✅ **Done.** **Gemini confirms before call/siren** (simple plan "Detection"; Layer 3 Component A, reduced). Before a call or siren action, make one cropped Gemini check per incident. If Gemini is down or over budget, YOLO's verdict stands and the event is marked `unverified`. | A false siren or 3am call is the most expensive false alarm | M |
| 8 | ✅ **Done** (`core/edge_protocol.py`: `X-Nightwatch-Protocol` header, event `schema_version`, `alert_rules.schema_version`; N and N-1 accepted, 426 otherwise). **Version field** on the edge protocol, event payload and rule row; backend accepts N and N-1 (design lessons §7) | Boxes in the field must keep working across backend changes | S |
| 9 | ✅ **Done** (`quality` on `webrtc-offer`; wall = sub, phones default sub, full screen main; agent falls back to main when the sub-stream gives no video). **Live view sub-stream for grids and phones, main stream full-screen** (simple plan) | Bandwidth/CPU | S (after 1) |
| 10 | ✅ **Done** (`GET /api/metrics/ops`, Operations section on `/app/usage`; `alert_history.delivered_at`, heartbeat `system` load). **Measure the other three numbers:** event→alert p95, false-alarm rate per rule, CPU/RAM per camera (design lessons §8). All the data already exists in `alert_history`, `events.feedback` and heartbeats; this is a query plus one page. | Can't tune what isn't measured | S |
| 11 | **Physical-camera pilot** (onboarding plan, Task 9): one Docker image with agent + pipeline, a timed walk-through on CP Plus/Hikvision/Dahua | Still the highest-value pre-pilot check; needs hardware | — |
| 12 | **App DB role without BYPASSRLS on Neon/Vercel.** `neondb_owner` has `rolbypassrls = true`, so RLS is skipped in the current deployment. Run `backend/scripts/runtime_role.sql` as the owner, point Vercel's `DATABASE_URL` at `nightwatch_runtime`, then set `REQUIRE_TENANT_RLS=true` (see `docs/workspace-rollout.md`) | Turns RLS on for real | ops |
| 13 | ✅ **Done** (migration `d8e0f2a4b6c8`). Analytics page, full-text search, skeletons and error boundaries, person down (unvalidated heuristic), crowd/occupancy estimates, foveation Phase 0 harness (gate not yet run), RLS on users/agents/ai_usage/chat_messages/audit_log, measured spend for setup runs and the call/siren check, read-time vision re-pricing, templates keyed by type, `place_unplaced` after migrations, tunable journey/setup knobs, replay regression-set export | Closes the "Not built" and "Known gaps" lists except 11 and 12 | — |

✅ **Done:** Redis pub/sub for WebSocket fan-out and agent command routing (A2, full fix): `app/core/bus.py`, owner keys per box, `run_once` for scheduled jobs. ✅ **Done:** opt-in cross-camera re-identification by appearance (`services/reid.py`, `agent/pipeline/reid.py`).

## 3. Not needed now: drop or defer

| Plan item | Source | Why not |
|---|---|---|
| Camera-to-Books (10 ERP modules, Tally connector) | 2026-08-26 spec + 3 plans | A different product. The simple plan rules out workflows and connectors until a paying customer needs them |
| Integrations page | 2026-08-31 spec (proposed) | The signed webhook already covers Zapier/Make/n8n |
| pgvector embedding search (Layer 3 Component B) | Layer 3 | Postgres full-text search over event descriptions answers "find events like X" without a new extension or model; build that if search is asked for |
| Agentic RAG summarize layer (Layer 3 Component C) | Layer 3 | The assistant + digests already cover it |
| Centrifugo, OpenBao/Infisical, per-tenant KMS keys, SQLCipher, Prometheus/SigNoz, Uptime Kuma, Locust, MLflow | Layer 3 §6 | Operational weight with no customer yet. Revisit at the first multi-instance or regulated pilot. Sentry's free tier is the one cheap exception worth adding |
| Kafka-based verification queue | Layer 3 §1.3 | No Kafka exists; the Postgres queue covers it |
| Visual workflow editor, OpenAPI connectors, computer-use, rosters, model registry, PTP clock sync, cricket pack, service split, table partitioning | universal architecture spec | Explicitly "Not now" in the simple plan |
| Renaming "Alerts" to "Agents" in the UI | simple plan | Naming churn with no behaviour change; the rule is already the agent row |
| Per-site bandwidth cap | design lessons §2 | Only one event upload per incident plus on-demand live view; add it when a site complains |
| Hard-case clip triggers + replay regression set | design lessons §3 | Valuable once there is real false-alarm data from a pilot; not before |
| Sign in with ChatGPT / "use my ChatGPT plan" | `2026-12-12-openai-logical-agents.md` (proposed) | Blocked on OpenAI approving a client ID and plan-usage scopes. Personal grants can't pay for monitoring, schedules or edge calls anyway, so it would only cover chat. Revisit after OpenAI approval |
| Versioned "logical agents" (tasks separate from devices, with draft → review → publish) | same spec | A rules table plus shadow mode already covers create → test silently → go live. Add a revision history to `alert_rules` only when a customer needs rollback |
| Fall detection, crowd counting, re-ID, foveated sampling | CLAUDE.md "Not built" | Unchanged: not validated, or gated by an evaluation |

## 4. PR #10 re-review: issues found and fixed in this pass

| Issue | Fix |
|---|---|
| **Escalation called people about events they were never notified about.** Switching a rule from shadow to live, or creating a live rule with a ladder, made the sweep escalate every matching unacknowledged event from the last 24h. | The ladder now climbs only when the rule's first notification for that event went out live (`alert_escalation._first_fired_live`). Two tests added; there were no escalation tests before. |
| WebSocket `event.created` was broadcast before the request committed (Layer 3 §6.2). A dashboard could be told about an event it could not load yet, or one that was rolled back. | Broadcast runs as a background task, after the commit. |
| `agent/internal/local_ui` was dead code (nothing imported it). | Deleted. |
| No `backend/.dockerignore` (A8): a locally built image could include `.env`. | Added. |

Commits pushed to the branch by the other session (63b81f4..9fd8dad), reviewed after merging:

| Issue | Fix |
|---|---|
| The new startup RLS check (`main.py` lifespan) raised on any DB connection error. A DB blip during a cold start stopped the API booting even with `REQUIRE_TENANT_RLS` off. | The check failing now only stops startup when `REQUIRE_TENANT_RLS=true`; otherwise it is logged. |

Also in those commits, checked and fine:
- CORS is restricted to `APP_PUBLIC_URL`, `DASHBOARD_BASE_URL` and `CORS_EXTRA_ORIGINS`. Vercel preview URLs must be added to `CORS_EXTRA_ORIGINS` or the browser will block them.
- Signal answers are bound to the socket that asked.
- Validation errors no longer echo submitted values.
- `source_agent_id` is taken from authentication, not the payload.
- Per-rule incident claims; shadow mode intact after the `alert_service` rewrite.

Checked and fine in the earlier commits:
- Device-token checks on every `/internal` write.
- OpenAI endpoint limits images (count, size, JPEG only) and has a per-box daily cap.
- The dispatcher drains only `queued`.
- RLS policies are permissive for unscoped paths (scheduler, dispatcher, `/internal`, super admin).
- Migrations apply and roll back cleanly on a fresh DB and were applied on Neon.
