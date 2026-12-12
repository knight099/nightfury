# Nightwatch — Action Workflows: Agents That Act


> **Reference only.** Build from `2026-12-12-simple-plan.md`.
Date: 2026-12-12. Status: design proposal. Extends `2026-12-12-universal-multi-agent-architecture-design.md` (agents, nodes, escalation broker) and answers the action-layer gap in `2026-12-12-competitor-openvector-analysis.md`.

## 1. Goal

Every detection can end in a completed action, not just a notification:
- **Automatic actions** — sound a siren, open a ticket, update the POS, call the manager.
- **One-tap human actions** — from the dashboard, WhatsApp, Slack, SMS, or the mobile app: acknowledge, dismiss, sound siren, unlock gate, talk down through a speaker, share clip, open ticket.
- **Easy to connect** — OAuth popup or API key, or import an OpenAPI spec, or bridge through Zapier/Make/n8n; a test button on every connection.
- **Easy to build** — templates, plain-English builder, simple visual editor, test against past events before going live.

## 2. Current state

| Area | Today | Where |
|---|---|---|
| Rules | `alert_rules`: match event_type/severity/camera/time/zone → channels | `backend/app/services/alert_service.py` |
| Channels | WhatsApp (Gupshup), email (SendGrid), webhook — hardcoded `if/elif` | `backend/app/services/notification_service.py::send` |
| Escalation | Ladder of rungs, swept every minute | `backend/app/services/alert_escalation.py` |
| Execution | Inline in `/internal/events` request; no queue, no retry, failure = `False` and a log line | `alert_service.evaluate_event` |
| Human actions | Event status (ack/resolve/dismiss) + feedback in the dashboard only | `api/events.py` |
| AI write path | Assistant creates *proposals*; a human applies them; confirm text is templated, never model-written | `backend/app/services/assistant/proposals.py` |
| Webhook security | No SSRF guard on user-supplied URLs; signed with the global `SECRET_KEY` (same key for every org and reused from session crypto) | `notification_service._send_webhook` |

The proposal/confirm pattern and templated summaries are kept and extended. Everything else in this table is replaced by the workflow engine below.

## 3. Concepts

| Concept | Definition |
|---|---|
| **Incident** | Events grouped across cameras/agents within a window (same site, zone, type). Workflows run per incident, not per event — less spam, fewer paid actions. |
| **Workflow** | Trigger → conditions → steps. Versioned. Attached to one or more agents, or org-wide. Replaces `alert_rules` + escalation ladder. |
| **Step** | `action`, `wait`, `wait_for` (ack/reply/condition), `approve`, `branch`, `parallel`, `set` (variables). |
| **Action** | One operation of a connector (`slack.post_message`, `twilio.call`, `edge.siren_on`, `jira.create_issue`). Typed inputs/outputs, risk level, location (edge/cloud). |
| **Connector** | Package of actions + auth method + manifest. Built-in, OpenAPI-generated, or bridge (Zapier/Make/n8n/webhook). |
| **Connection** | An org's authorised instance of a connector (OAuth tokens/API key, scopes, allowed actions). |
| **Action button** | A human action exposed on an incident card across all surfaces. |

## 4. Workflow definition

Same declarative style as agent specs. Example — factory:

```yaml
workflow: forklift-near-miss
trigger: {agent: forklift-pedestrian-safety, event: proximity_violation}
conditions:
  - incident.severity >= high
  - time.in(shift: [day, night])
steps:
  - parallel:
      - action: edge.siren_on            # runs on the node, works offline
        with: {output: dock-1-siren, duration: 10s}
      - action: whatsapp.send
        with: {to: role:shift-lead, template: near_miss, clip: true}
        buttons: [acknowledge, false_alarm, stop_line]
  - wait_for: {acknowledged: true, timeout: 2m}
    on_timeout:
      - action: twilio.call
        with: {to: role:plant-manager, say: "Unacknowledged near-miss at dock one"}
  - action: servicenow.create_incident
    with: {category: safety, evidence: incident.clip_url}
```

Example — restaurant:

```yaml
workflow: table-ready
trigger: {agent: dining-tables, event: table_cleared}
steps:
  - action: toast_pos.update_table   # OpenAPI-generated connector
    with: {table: event.zone, status: available}
  - action: push.notify
    with: {to: role:host, text: "Table {{event.zone}} is ready"}
```

## 5. Action catalog

| Group | Actions | Runs on |
|---|---|---|
| Notify | push (mobile/PWA), WhatsApp (interactive buttons), SMS, voice call (TTS), email, Slack, Teams, Telegram | cloud |
| Edge / physical | siren/strobe, relay/GPIO, ONVIF relay output, PA/IP speaker announcement and two-way talk-down, PTZ preset, door/gate via ONVIF/Modbus/MQTT, start/stop local recording, bookmark | node |
| Work management | Jira, ServiceNow, Zendesk, Linear, Asana task/ticket | cloud |
| Business systems | POS, CRM, ERP, WMS, MES via OpenAPI import or prebuilt (e.g. Toast, Square, Shopify, Salesforce, HubSpot, SAP) | cloud |
| Data | Google Sheets/Excel row, S3/GCS export, generic HTTP, signed webhook, MQTT publish | cloud or node |
| Bridges | Zapier, Make, n8n — one connector reaches thousands of apps on day one | cloud |
| Nightwatch | create/merge incident, assign, set status, share clip link, start live view, run digest, ask the camera (T3 verify) | cloud |
| Computer use | operate a desktop app on a site PC — phase 3, always behind approval | node |

Shipping order: Bridges + webhook + Slack/Teams/WhatsApp/SMS/voice/push + edge siren/relay first (widest coverage, least code), then ticketing, then OpenAPI import, then prebuilt business connectors by vertical demand.

## 6. Connector framework

### 6.1 Manifest

```json
{
  "id": "slack", "version": "1.2.0",
  "auth": {"type": "oauth2", "scopes": ["chat:write", "files:write"]},
  "actions": [{
    "id": "post_message", "risk": "low", "location": "cloud",
    "input": {"$ref": "#/schemas/PostMessage"},
    "output": {"$ref": "#/schemas/MessageRef"},
    "idempotency": "header:X-Idempotency-Key",
    "rate_limit": {"per_connection": "1/s"}
  }],
  "callbacks": [{"id": "button_click", "verify": "slack_signature"}]
}
```

### 6.2 Ways to add a connector
1. **Built-in** — maintained by us, Python module + manifest.
2. **OpenAPI import** — customer pastes a spec URL; backend generates actions from operations, the user picks which to enable and maps auth. Generated actions default to `risk: medium`. (Same idea as OpenVector's "connector from documentation", but deterministic and reviewable.)
3. **Bridge** — Zapier/Make/n8n app or signed inbound/outbound webhook.
4. **Edge driver** — Go plugin on the node for GPIO/Modbus/ONVIF/MQTT/speakers; discovered devices appear as connections automatically.

### 6.3 Connecting (UX)
- OAuth: popup → back with "Connected as …" → **Send test** button.
- API key: one field + test.
- WhatsApp/SMS: verify number by code.
- Edge devices: discovered during node scan; user names them ("Dock 1 siren"), presses **Test**.
- Each connection lists allowed actions; nothing else can be called.

### 6.4 Secrets
- Stored per connection, envelope-encrypted (KMS data key per org); never sent to nodes. Edge actions use node-local device credentials only.
- OAuth refresh handled by the engine; revoking a connection stops all workflows using it with a visible error.
- Webhooks signed with a **per-connection secret**, not `SECRET_KEY`.
- Outbound HTTP through an egress guard: resolve DNS, block private/link-local/metadata ranges, re-check after redirects, size/time limits.

## 7. Execution engine

### 7.1 Placement
The backend compiles each workflow version into an execution plan and splits steps by location:
- **Edge steps** (siren, relay, speaker, PTZ, local record) are shipped to the node with the agent plan and run there — sub-second, and they still fire when the internet is down.
- **Cloud steps** run in backend action workers.
- The node reports edge step results via the outbox; the cloud run continues from them.

### 7.2 Durability
- Event ingestion only writes the event + an outbox row in the same transaction. Nothing slow runs in the request (today notifications run inline).
- A **Postgres-backed job queue** (`FOR UPDATE SKIP LOCKED`) drives `workflow_runs`/`step_runs` — no new infrastructure. Move to Temporal only if workflow complexity demands it.
- At-least-once with idempotency key `(run_id, step_id, attempt-independent)` passed to connectors that support it.
- Retries with exponential backoff and jitter, per-action timeouts, dead-letter after N attempts, visible in the run log.
- Per-connection rate limits and circuit breakers so one broken integration doesn't stall others.
- **Durable timers** (`wait`, `wait_for` timeouts) stored as scheduled jobs — replaces the one-minute escalation sweep and gives exact timing.

### 7.3 Incident grouping
Events → incident if same site + zone + event family within a window (default 2 min, per workflow override). Workflow runs once per incident; later events update the incident and its message ("3 more detections") instead of new alerts.

### 7.4 Notification hygiene
- Per-recipient rate caps and quiet hours, with severity override.
- Channel cost ladder: push → WhatsApp/Slack → SMS → voice. Paid channels only on escalation.
- Digesting of low-severity incidents into the existing digest service.

## 8. Human actions through the platform

### 8.1 Action Inbox
One queue of open incidents per user (respects org + site scope), on web and mobile/PWA:
- evidence: synced clips from every involved source, timeline, agent reason, tier that decided, verification status
- buttons defined by the workflow and the user's role: **Acknowledge, False alarm, Resolve, Assign, Sound siren, Talk down, Unlock gate, Open ticket, Share clip, Live view**
- keyboard shortcuts for control rooms

### 8.2 Same buttons everywhere
- WhatsApp interactive buttons, Slack Block Kit, Teams adaptive cards, push notification actions, SMS reply codes ("1 = ack, 2 = false alarm").
- Every callback is signed, mapped to a Nightwatch user (linked phone/Slack identity), permission- and site-checked, then executed as that user. Unlinked responders can only acknowledge.
- **False alarm** feeds the agent's feedback dataset (learning loop in the universal design).

### 8.3 Approvals and risk
| Risk | Examples | Default |
|---|---|---|
| low | notify, bookmark, ticket | automatic |
| medium | POS/CRM write, generated OpenAPI actions, PTZ | automatic, configurable to approval |
| high | unlock door, stop machine, call emergency services, computer use, bulk actions | human approval required; optional two-person rule; approval expires |

- Approvals reuse the assistant proposal pattern: the confirm card text is **templated from the plan**, never model-written.
- Full audit log per action: who/what triggered, inputs (secrets redacted), response, evidence links.

## 9. Making it easy to use

1. **Template gallery** per vertical — each template = agent(s) + workflow(s) + required connections. Install → prompted for the missing connections and roles → test → live.
2. **Plain-English builder** — "When a forklift gets within 2 m of a person at dock 1, sound the siren and WhatsApp the shift lead; if nobody acknowledges in 2 minutes, call the plant manager." The LLM produces a draft workflow + agent spec **once at authoring time**; the UI shows it as steps plus a templated summary; ambiguities become questions ("Which siren?", "Who is the shift lead?"). Extends the NL step-sequence compiler and the assistant's proposal path (`_SCHEMAS` gains `workflow`).
3. **Visual editor** — linear step list with wait/branch blocks; no free-form graph canvas in v1.
4. **Simulate before deploy** — run the workflow against the last 7 days of events: "would have fired 12 times; 3 calls; est. cost ₹X". Dry-run mode marks actions as simulated.
5. **Test event** button — fires a synthetic event through the real path (extends `POST /api/alerts/test`).
6. **Roles, not people** — workflows target roles (`shift-lead`, `host`); a roster/on-call schedule resolves people at run time.
7. **Run history** — per workflow: runs, step timings, failures with a "retry" button.
8. **Migration** — every existing alert rule and escalation ladder is converted automatically into an equivalent workflow; users see no behaviour change.

## 10. Data model

```
incidents(id, org_id, site_id, status, severity, family, zone, first_event_at, last_event_at, assignee_id)
incident_events(incident_id, event_id)
connectors(id, version, manifest JSONB, source[builtin|openapi|bridge|edge], org_id NULL for builtin)
connections(id, org_id, connector_id, name, auth_ref (KMS), scopes, allowed_actions[], status, node_id NULL)
workflows(id, org_id, site_id NULL, name, version, spec JSONB, compiled JSONB, status, created_by)
workflow_bindings(workflow_id, agent_spec_id NULL)
workflow_runs(id, workflow_id, version, incident_id, status, started_at, finished_at)
step_runs(id, run_id, step_id, location, status, attempt, idempotency_key, input_redacted, output, error, due_at)
action_approvals(id, step_run_id, requested_at, decided_by, decision, expires_at)
action_audit(id, org_id, actor_kind, actor_id, connection_id, action, ts, request_hash, result)
rosters(id, org_id, site_id, role, schedule JSONB, members[])
identity_links(user_id, channel, external_id, verified_at)
```

`alert_rules`, `alert_history` remain read-only during migration, then dropped.

## 11. Architecture optimisations

### 11.1 Backend split (same codebase, separate entrypoints)
| Process | Role | Scaling |
|---|---|---|
| `api` | REST, stateless | horizontal |
| `realtime` | browser WS + agent control WS; Redis-routed so any API instance can reach any socket | horizontal with routing |
| `actions` | workflow engine, connector calls | horizontal, queue-driven |
| `scheduler` | digests, retention, fleet sweeps; single leader via Redis lock | one active |

This fixes the multi-worker signaling/broadcast gap and keeps slow integrations out of request paths.

### 11.2 Event pipeline
- Ingest = insert event + outbox in one transaction; return. Alert/workflow evaluation, WS broadcast, incident grouping run from the outbox.
- Compiled workflow triggers cached per org and invalidated on version change.
- Events table partitioned by month; JSONB payload with targeted indexes; retention drops partitions instead of row deletes.

### 11.3 Edge
- Workflow trigger conditions compiled into the node's agent plan so local actions don't wait for a cloud round-trip.
- Edge action drivers are Go plugins in the existing agent binary; no Python involvement.
- The node keeps a small local copy of active rosters for offline siren/speaker actions only — never connector secrets.

### 11.4 Cost
- Incident grouping + per-recipient caps cut paid notifications.
- Cheapest channel first; voice/SMS only on escalation.
- T3 "ask the camera" verification only on high-risk actions before they run (avoid false-alarm door unlocks and calls).
- Bridges cover the long tail instead of building and maintaining hundreds of connectors.

### 11.5 Observability
Per workflow: event→first-action latency, success rate, retries, approval wait time, false-alarm rate. Per connector: error rate, rate-limit hits, token expiry warnings.

## 12. Security requirements
- SSRF egress guard on every outbound HTTP action (fix existing webhook sender).
- Per-connection signing secrets; stop reusing `SECRET_KEY`.
- All button callbacks signature-verified, replay-protected (nonce + expiry), permission-checked as the linked user.
- High-risk actions: approval + audit + optional two-person rule; never triggered by model output alone.
- Workflow and connection CRUD scoped by `org_id` **and** `scope_to_sites`.

## 13. Phases

| Phase | Scope | Exit criterion |
|---|---|---|
| 0 | Gap-review P1 fixes; SSRF guard + per-connection webhook secret | negative tests pass |
| 1 | Outbox + Postgres job queue + `actions` process; incidents; migrate alert rules/escalation to workflows; WhatsApp/Slack/Teams/SMS/voice/push/webhook/Zapier-Make-n8n connectors | existing alerts behave identically; retries visible |
| 2 | Action Inbox + buttons on all channels + identity linking + approvals + audit | ack/false-alarm from WhatsApp updates the incident |
| 3 | Edge action drivers (siren, relay, ONVIF output, speaker talk-down, PTZ) executed on node, offline-capable | siren fires with WAN unplugged |
| 4 | Template gallery, plain-English builder, visual editor, simulation | new user installs template → first action on live stream < 20 min |
| 5 | OpenAPI import, ticketing, vertical business connectors | first POS/CRM write in a pilot |
| 6 | Computer-use actions behind approval | approved desktop action on a pilot PC |
