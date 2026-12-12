# Design Lessons from Proven Systems → Changes for Nightwatch

Date: 2026-12-12. Companion to `2026-12-12-simple-plan.md`. Short on purpose.

## 1. Frigate (open-source NVR with object detection)
**How they do it:** one connection per camera through a restreamer (go2rtc), shared by detection, recording, and live view. Low-res sub-stream for detection, main stream for recording/viewing. Frames handed between processes through shared memory, never copied through queues. A small pool of detector workers serves all cameras; detector backend (CPU, GPU, NPU) is a config choice.

**For us:**
- Pull each NVR channel **once** on the edge box and fan out to detection + live view. Many NVRs cap concurrent RTSP sessions; today detection and live view open separate pulls.
- Evaluate embedding **go2rtc** (Go, MIT licence) in the agent instead of maintaining our own `webrtcsignal` code — it already does RTSP → WebRTC, sub/main stream handling, and many camera quirks.
- One shared YOLO worker for all cameras (already in the simple plan).

## 2. Verkada (hybrid cloud cameras)
**How they do it:** the camera does the detection; idle uplink is only metadata (~20–50 kbps per camera, vendor figure). Video leaves the site only when someone watches. Admins can cap bandwidth per site.

**For us:**
- Matches our model. Add a **per-site bandwidth cap** for live view and uploads, and report idle uplink per box as a health number.
- Live view default = sub-stream; main stream only on full-screen.

## 3. Tesla data engine
**How they do it:** new models run in **shadow mode** (predict, don't act) and their disagreements are collected. Small "trigger" rules on the device pick out hard cases to upload. Every wrong prediction becomes a permanent test case.

**For us:**
- **Shadow mode for agents and models:** a new agent or YOLO model runs silently for a few days, shows "would have alerted N times", then the user turns it on. Cuts false-alarm complaints at launch.
- **Hard-case triggers:** upload a clip only when YOLO and Gemini disagree, or a user taps "False alarm".
- **Replay test set:** those clips become a regression suite run on every model or rule change.

## 4. Boring technology (Dan McKinley; Dagster, Basecamp)
**How they do it:** few, well-known tools; Postgres does queues too (`FOR UPDATE SKIP LOCKED`) until load proves otherwise.

**For us:**
- Action queue = a **Postgres jobs table**, written in the same transaction as the event. The event and its alert job commit together or not at all, so nothing is lost or doubled. (Replaces "Redis queue" in the simple plan.)
- No Kafka, no Temporal, no microservices.

## 5. Everything fails (Werner Vogels / Amazon)
**How they do it:** assume the network, disk, and dependencies fail; retry safely with idempotency keys; degrade instead of stopping.

**For us:**
- Edge saves the event before uploading; every event carries its own ID; backend ignores duplicates (gap-review A4/A6).
- If Gemini is down or over budget, YOLO's verdict stands and the event is marked unverified.
- `/health` checks DB and Redis, not just "process is up".

## 6. Make the safe path the only path
**How they do it:** enforce critical rules in one place so a forgotten line can't break them.

**For us:** both cross-tenant bugs (internal writes, alerts site scope) came from per-endpoint filters someone forgot. Add **Postgres row-level security** on tenant tables, keyed by `org_id` and allowed sites set per request. Endpoint filters stay, RLS is the backstop.

## 7. One-way vs two-way doors (Amazon)
**How they do it:** move fast on reversible choices; slow down only on ones that are hard to undo.

**For us:** the hard-to-undo parts are the **edge ↔ backend protocol**, the **event schema**, and the **agent row format** — devices in the field must keep working. Version all three (`v` field, backend accepts N and N-1). Everything else (UI, templates, models) can change freely.

## 8. Measure first
Track four numbers before optimizing anything:
1. Event → alert delivered, p95 seconds
2. False-alarm rate per agent
3. Gemini calls and cost per camera per day (needs `usage_metadata` recorded)
4. CPU/RAM per camera on the edge box

## Changes applied to the simple plan
| Was | Now |
|---|---|
| Redis queue for actions | Postgres jobs table, same transaction as the event |
| — | Single pull per camera, shared by detection + live view; evaluate go2rtc |
| — | Shadow mode before an agent goes live |
| — | Postgres row-level security as tenant backstop |
| — | Version field on edge protocol, event schema, agent row |

## Sources
- Frigate: https://github.com/blakeblackshear/frigate · https://github.com/blakeblackshear/frigate/releases/tag/v0.12.0 · https://www.greptile.com/grepository/blakeblackshear/frigate/docs/detection-pipeline
- Verkada: https://www.verkada.com/blog/scale-your-camera-deployment-with-verkadas-bandwidth-aware-hybrid-cloud/ · https://www.verkada.com/blog/reducing-bandwidth-consumption-cloud-camera/
- Tesla data engine: https://spectrum.ieee.org/tesla-autopilot-data-deluge · https://codecompass00.substack.com/p/tesla-data-engine-trigger-classifiers · https://dynamically-typed.netlify.app/stories/2021/karpathy-autopilot-cvpr
- Postgres as queue: https://dagster.io/blog/skip-kafka-use-postgres-message-queue · https://www.morling.dev/blog/you-dont-need-kafka-just-use-postgres-considered-harmful
