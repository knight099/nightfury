# Nightwatch — The Simple Plan

Date: 2026-12-12. This is the plan to build from. It supersedes, for build purposes, `2026-12-12-universal-multi-agent-architecture-design.md` and `2026-12-12-action-workflows-design.md`, which stay as long-term reference only.

## Three things a user sees

| Thing | What it is |
|---|---|
| **Source** | A camera or microphone connected to the edge box or a PC running our app |
| **Agent** | What to watch for, on which sources. Picked from a template or written in plain English |
| **Action** | What happens when the agent sees it |

That's the whole product. No workflows, connectors, rosters, or graph editors.

## An agent is one row

```yaml
name: Forklift near people
sources: [dock-cam-1, dock-cam-2]
watch: person within 2m of forklift        # template or plain English → compiled once
actions:
  - siren: dock-1                           # runs on the edge box
  - whatsapp: shift-lead
  - if_not_acknowledged: 2m
    call: plant-manager
```

- Plain English is turned into this row **once**, when the user saves. The user sees it and edits it. AI is not used at runtime for this.
- Existing alert rules become agents automatically.

## Four actions only (v1)

| Action | Covers |
|---|---|
| **Notify** — WhatsApp, SMS, email, app push | almost every alert |
| **Call** — voice call that reads the alert | escalation |
| **Webhook** — signed POST | every other app via Zapier/Make/n8n; no custom connectors |
| **Edge output** — siren, relay, speaker | physical response, works offline |

Plus one optional step: **if not acknowledged in X minutes, do the next action.**

## Three buttons, everywhere

**Acknowledge · False alarm · Sound siren** — on the dashboard and inside the WhatsApp message.
"False alarm" is saved as training data.

## Live view — streamed from the NVR, never stored

- User opens a camera → the edge box pulls that channel from their NVR over the LAN and sends it straight to the browser/phone over WebRTC.
- Direct connection first; coturn relay only when the network blocks a direct one. Our servers only pass the connection setup messages, never the video.
- Nothing is recorded or stored by us. The stream stops when the user closes it. The NVR stays the recorder.
- The only media we keep is the snapshot and short clip attached to an alert.
- Already built: `agent/webrtcsignal/` + control WebSocket + `deploy/coturn/`. To do: use the NVR sub-stream for phones/grids and main stream for single full-screen view.

## Detection — cheap by default

1. Motion / sound level → nothing happens without it.
2. YOLO + tracking + the agent's rule → decides almost everything.
3. Gemini → only to confirm before a **call** or **siren**, or when there's motion but YOLO recognises nothing. One call per incident, cropped image, daily cap per site.

## What to change in the code

| Change | Why |
|---|---|
| Add `actions` list to alert rules; rename to agents in the UI | reuse what exists |
| Run actions from a Postgres jobs table written in the same transaction as the event, with retry | today alerts run inside the event request with no retry; nothing lost or doubled |
| Pull each camera once on the edge box, shared by detection + live view (evaluate go2rtc) | NVRs limit concurrent streams |
| Shadow mode: a new agent runs silently and shows "would have alerted N times" before going live | fewer false alarms at launch |
| Postgres row-level security on tenant tables | backstop for forgotten org/site filters |
| Version field on edge protocol, event schema, agent row | devices in the field keep working |
| Group events into one incident per zone per 2 min | stops alert spam |
| One shared YOLO model per edge box instead of one per camera | less RAM/CPU |
| Run YOLO on the camera's low-res sub-stream | less CPU |
| Remove the "send every frame to Gemini when YOLO is off" path | cost |
| Delete `relay/`, `worker/`, MJPEG server, duplicate agent modules, committed binaries | less code to maintain; a cloud VM can run the same edge app if ever needed |
| SSRF guard + per-org secret on webhooks | current sender has neither |

## Not now

Visual workflow editor, OpenAPI connectors, computer-use, rosters, model registry, PTP clock sync, cricket pack, backend split into services, table partitioning. Revisit when a paying customer needs one.

## Order

1. Security fixes from the gap review (tenant checks, default secrets, alerts site scope, webhook guard).
2. Agents with the four actions, the queue, incident grouping, the three buttons.
3. Shared YOLO + sub-stream + remove Gemini-per-frame.
4. Templates for one vertical (factory) and the plain-English box. Pilot on real cameras.
5. Delete relay/worker and duplicates.
