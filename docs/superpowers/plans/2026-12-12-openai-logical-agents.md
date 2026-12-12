# ChatGPT and Logical Agents Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let a user define, test, operate and question a versioned monitoring task with optional ChatGPT sign-in and separately authorized plan usage.

**Architecture:** Keep physical devices, local accounts and the existing action queue. Add a logical task registry, scoped execution ledger and AI provider interface. Keep interactive billing separate from unattended work.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, PostgreSQL, Redis, Python edge pipeline, Next.js, TypeScript and TanStack Query.

**Spec:** [ChatGPT account linking and logical agents](../specs/2026-12-12-openai-logical-agents.md). Planning baseline `015bc25`. All items below are proposed.

## Global Constraints

- Preserve `agents`, device tokens, `agent_id`, `/api/agents`, `/app/agents/[id]`, password login and existing delivery behavior.
- Scope each logical agent to one organization and site. Validate every camera. Use the caller’s current permissions at read, approval and execution.
- Start all new backend flags off. Expose effective capabilities through authenticated settings. Keep client secrets and provider tokens server-side.
- Permit personal grants only for the consenting user’s interactive text questions and workflow drafts. Never silently change payer.
- Limit assistant turns to five model rounds, ten tools and 30 seconds. Approval is required for mutations. Replays and shadow runs cannot send actions.
- Backend paths below are relative to `backend/`. Frontend and edge paths are relative to the repository root. Use a **disposable** PostgreSQL database for `TEST_DATABASE_URL` and isolated Redis. Pytest drops tables. Use another disposable database for migration rehearsals. Never run these fixtures against shared Neon.
- For each task run the named test before implementation and confirm a failure for the intended reason. Rerun after implementation and require all assertions to pass. Commit the task separately with its tests. Run backend commands from `backend/`.

## Review Focus

| Failure case | Required outcome | Task |
| --- | --- | --- |
| Consent callback arrives after logout or twice | No link or session on invalid redemption | 2 |
| Two tabs renew a grant while the user disconnects | Revoked grant stays revoked | 3 |
| Two admins approve the same stale draft | At most one valid change | 1, 6 |
| Camera moves while offline events are waiting | Original source preserved, no duplicate effects | 5 |
| Model emits many calls in one round or receives misleading event text | Independent limits and approval checks hold | 7 |

## Delivery order and file ownership

Tasks 2–3 cover identity and delegated inference. Tasks 4–6 cover the domain model and runtime. Both tracks can proceed after task 1. Task 7 connects them through interfaces, using a fake provider until approved. Tasks 8–9 ship the UI and pilot. Managed AI and logical agents can ship while OAuth enrollment is pending.

Use existing `app/main.py` for router registration, `app/config.py` for flags and `app/models/__init__.py` for model imports. Add ordered migrations in `alembic/versions/` after the current head, rebasing concurrent migrations before merge. Keep credential tables separate from task data. Extend `app/core/rls.py` and frozen migration policies together. Test with an ordinary runtime role and explicit tenant filters, including system jobs.

### Task 1 — Share approval policy

**Files:** `app/api/alerts.py`, `app/services/assistant/proposals.py`, `app/models/proposal.py`, migration `proposal_result`, new `app/services/rule_commands.py`, `tests/services/test_rule_commands.py`.

- [ ] Write tests for manual and proposed creation with identical fixtures. Expect the same allowed cameras, site, webhook validation and shadow mode. Reject revoked permissions. Two independent transactions approving one proposal must return one rule ID.
- [ ] Run `uv run python -m pytest -q tests/services/test_rule_commands.py` and confirm the missing shared behavior.
- [ ] Extract `create_rule(db, actor, body: CreateAlertRuleRequest) -> AlertRule`. Reuse target checks and destination policy. Lock proposals with `FOR UPDATE`, store the immutable payload digest and persist the applied resource ID and reject expired, rejected or changed payloads. Keep audit and writes in one transaction.
- [ ] Rerun with `tests/api/test_security_fixes.py tests/services/test_shadow_mode.py`. Commit shared rule authorization.

### Task 2 — Link a ChatGPT identity and issue a local session

**Files:** new `app/api/openai_auth.py`, `app/services/openai_identity.py`, `app/models/external_identity.py`, migration `external_identities`, `app/api/auth.py`, `app/core/sessions.py`, `tests/api/test_openai_auth.py`.

- [ ] Test with a mock issuer, signed test tokens, rotating JWKS and a fake clock. Assert rejection for wrong issuer, audience, nonce, expired state, reused code, unbound browser, disabled user and link after logout. Matching email alone must never link accounts.
- [ ] Run `uv run python -m pytest -q tests/api/test_openai_auth.py` and verify missing routes.
- [ ] Add `OPENAI_SIGNIN_ENABLED`. Store unique `(issuer, client_id, subject)` and local user ID. Implement `POST /api/auth/openai/start` with intent `link` or `login`, `GET /api/auth/openai/callback` and `POST /api/auth/openai/finish`. Bind five-minute Redis state to the browser and intent. Consume it atomically. Use a maintained OIDC library with S256 PKCE and the provider checks in the spec. Complete linking after explicit confirmation. Finish login through the shared local session creator.
- [ ] Add `DELETE /api/auth/openai/link` with recent local reauthentication, last-method protection and grant cleanup. Deny impersonated linking. Redact callback queries at proxy and application layers.
- [ ] Repeat tests with password login, logout-all and mandatory password changes. Commit identity-only login with the feature disabled.

### Task 3 — Route managed and delegated requests

**Files:** new `app/models/ai_grant.py`, migration `ai_grants`, `app/services/ai/router.py`, `app/services/ai/openai_responses.py`, `app/api/ai_connections.py`, `app/services/digest/spend_tracker.py`, `tests/services/test_ai_router.py`.

- [ ] Test identity-only, denied consent, wrong user or tenant, impersonation, plan exhaustion, unsupported model, concurrent renewal and disconnect. Assert zero personal requests for device, schedule and queue calls. Assert zero managed retries on personal failure.
- [ ] Run `uv run python -m pytest -q tests/services/test_ai_router.py` and confirm the router is missing.
- [ ] Implement `select_provider(actor, org_id, purpose, payer) -> Provider` and `Provider.generate(request) -> AIResult` with text, structured tool calls, usage and finish reason. Wrap existing Gemini clients. Keep the existing managed vision proxy independent. Use a fixed OpenAI destination for delegated Responses. Validate typed output before returning it to tools.
- [ ] Add `OPENAI_PLAN_ENABLED` and `GET /api/ai-connections`, `POST /api/ai-connections/openai/consent`, `DELETE /api/ai-connections/openai`. Reuse the OAuth transaction with a distinct intent. Encrypt tokens with a managed key. Key grants by identity and organization. Use a refresh lock and compare-and-swap generation so a disconnect wins. Record payer and usage without token material. Fail closed on unavailable entitlement or budget checks.
- [ ] Rerun tests including mocked stream interruption. Commit the adapter. Keep real scopes and capabilities gated on the approved client contract.

### Task 4 — Create the logical registry

**Files:** new `app/models/logical_agent.py`, migration `logical_agents`, `app/api/logical_agents.py`, `app/schemas/logical_agent.py`, `scripts/backfill_logical_agents.py`, `tests/api/test_logical_agents.py`.

- [ ] Test two tasks on one camera, one task on two cameras, mixed sites, deleted sources, unauthorized access and two backfill passes. Assert one mapping per eligible rule and unchanged delivery counts.
- [ ] Run `uv run python -m pytest -q tests/api/test_logical_agents.py`.
- [ ] Add `logical_agents`, `logical_agent_revisions`, `logical_agent_sources` and `logical_agent_rule_bindings`. Use unique agent/revision numbers and unique legacy rule mappings. Store owner, creator, status, active revision and immutable normalized definition with content hash. Enforce tenant and site consistency in writes and database constraints.
- [ ] Behind `LOGICAL_AGENTS_ENABLED`, implement list, create and detail under `/api/logical-agents`. Add `POST /{id}/revisions` with `expected_revision`. Return 409 on stale changes. Require admin for edits. Scope reads before pagination. Flag orphaned ownership for review.
- [ ] Backfill in dry-run mode by default. Require `--apply` to create mappings. Report excluded ambiguous and cross-site rules. Rehearse twice on fixtures, compare counts and RLS results, then commit the additive registry.

### Task 5 — Attribute events and persist executions

**Files:** `app/models/event.py`, `app/models/alert_history.py`, `agent/pipeline/event_packager.py`, `agent/pipeline/offline_queue.py`, `app/api/internal.py`, `app/schemas/event.py`, `app/services/alert_service.py`, `app/services/action_dispatcher.py`, new `app/models/agent_run.py`, migration `agent_runs`, `tests/services/test_agent_runs.py`.

- [ ] Test lost acknowledgments, offline replay after reassignment, old clients without IDs, rollback after matching, two tasks sharing an event, expired leases and uncertain sends. Verify one durable effect per action key.
- [ ] Run `uv run python -m pytest -q tests/services/test_agent_runs.py`.
- [ ] Generate a stable client event UUID before buffering. Accept it optionally during migration. Deduplicate by organization, authenticated source and client UUID using a partial unique index. Return the original event ID on retries. Mark legacy attribution as inferred and exclude uncertain historical task matches.
- [ ] Add `agent_runs`, `agent_run_steps` and `agent_run_events`. Pin the revision when accepting a trigger. Uniquely key production runs by task and trigger, effects by run, action, recipient and escalation rung. Store run references on existing alert history. Commit inbox, evaluation, evidence and queued effects together. Keep durable suppression state authoritative across rollbacks.
- [ ] Reuse the dispatcher with leases, bounded retry and reconciliation for unknown outcomes. Ensure exactly one evaluator owns each migrated rule. Rerun with `tests/services/test_action_dispatcher.py tests/services/test_incident_priority.py` and edge offline queue tests. Commit the execution ledger.

### Task 6 — Review and publish revisions

**Files:** new `app/services/logical_agent_lifecycle.py`, `app/api/logical_agents.py`, `app/services/assistant/proposals.py`, `app/api/cameras.py`, `tests/services/test_agent_lifecycle.py`.

- [ ] Test replay and shadow with outbound send spies. Require zero calls. Test stale approvals, incompatible shared sequences, paused queues and rollback preserving old evidence.
- [ ] Run `uv run python -m pytest -q tests/services/test_agent_lifecycle.py`.
- [ ] Implement `transition(db, actor, agent_id, expected_revision, action) -> Revision` for validate, replay, shadow, publish, pause, rollback and archive. Expose corresponding POST actions. Store approval against the exact hash. Replay uses a separate run namespace. Lock the active revision, apply validated rule and camera changes atomically and bump affected device assignment versions. Hold pending effects on pause.
- [ ] Return an impact preview before shared edits. Refuse conflicts. Republish a prior revision with a new number for rollback. Rerun tests and commit the lifecycle.

### Task 7 — Ground chat and workflow drafts

**Files:** `app/api/chat.py`, `app/api/assistant.py`, `app/services/assistant/loop.py`, `app/services/assistant/registry.py`, `app/services/sequence_compiler/deps.py`, new `app/services/agent_context.py`, migration `logical_agent_threads`, `tests/services/test_agent_turns.py`.

- [ ] Test a historical question outside the latest 25 events, missing evidence, revoked access, cross-task history, instruction-like event text, repeated tools, eleven tool calls in one round and timeout.
- [ ] Run `uv run python -m pytest -q tests/services/test_agent_turns.py`.
- [ ] Implement `POST /api/logical-agents/{id}/chat` with message, conversation ID, payer and intent `ask` or `draft`. Resolve user, site and task server-side. Bind threads to local user and task. Scope history and tools to authorized evidence. Return citations, query range, completion state and optional proposal ID. Keep device chat compatible.
- [ ] Apply the global limits before each dispatch. Record redacted traces and actual usage where available. Route approved calls through task 3. Persist drafts only. Require task 6 approval for publication. Apply retention and deletion to conversations, run context and summaries.
- [ ] Rerun with `tests/test_chat.py`. Commit the grounded assistant and limits.

### API contracts for task 8

All IDs are UUIDs. Return 404 for inaccessible resources, 403 for disallowed operations on visible resources, 409 for stale revisions, 422 for invalid definitions and 429 for exhausted budgets. A provider failure returns 503 with a safe reason code. Return paginated collections as `{items, page, pages, total}` using the same authorization filters for rows and totals.

| Endpoint | Producer | Result |
| --- | --- | --- |
| `GET /api/ai-connections` | Task 3 | `{signin_enabled, linked, plan_enabled, grant_status, allowed_payers, last_used_at}` |
| `GET /api/logical-agents/{id}` | Task 4 | `{id, name, site_id, owner_id, status, active_revision, sources, allowed_actions}` |
| `GET /api/logical-agents/{id}/runs`, `/events`, `/usage` under the same prefix | Task 5 | Paginated runs and evidence, aggregated usage by provider, payer and revision |
| `GET /api/logical-agents/{id}/revisions` | Task 6 | Paginated immutable revisions, change summaries and approval state |
| `POST /api/logical-agents/{id}/chat` | Task 7 | `{conversation_id, text, citations, range, stopped_early, proposal_id}` |

### Task 8 — Connect the frontend

**Files:** `frontend/src/lib/api.ts`, `frontend/src/app/login/page.tsx`, `frontend/src/app/app/settings/page.tsx`, `frontend/src/components/v2/SidebarV2.tsx`, new `frontend/src/app/app/automations/page.tsx`, `frontend/src/app/app/automations/[id]/page.tsx`, `frontend/src/app/auth/openai/finish/page.tsx`, `frontend/e2e/logical-agents.spec.ts`.

- [ ] Add Playwright as a dev dependency with local mocked routes. Run `npx playwright test e2e/logical-agents.spec.ts` in `frontend/` and observe missing pages.
- [ ] Wire **Continue with ChatGPT**, **Link account**, **Use my ChatGPT plan** and **Disconnect** to independent capabilities. Show current payer, quota errors, denied consent and recovery. Keep provider secrets out of browser storage. Configure the same-origin callback proxy for the actual frontend/backend deployment.
- [ ] Keep Devices deep links. Add AI Agents with create, sources, workflow, chat, events, runs, usage and revisions. Show approval diff and replay results. Confirm publish, pause and rollback. Expose organization policy and aggregate spend to authorized admins only.
- [ ] Verify owner, viewer and superadmin at 375 and 1440 pixels. Test keyboard navigation, returning from sign-in, expired state and both `NEXT_PUBLIC_NEW_UI` values. Run the browser suite and `npm run build`. Commit the workspace.

### Task 9 — Evaluate and release

**Files:** new `backend/tests/evals/test_agent_cases.py`, `backend/tests/evals/cases.json`, `docs/workspace-rollout.md`, `.github/workflows/deploy.yml`.

- [ ] Create versioned synthetic cases with expected evidence IDs, tool arguments, approvals, final state and payer. Include empty ranges, provider failure, ambiguous time zones, repeated triggers and malicious instructions embedded in retrieved data.
- [ ] Run `uv run python -m pytest -q tests/evals`. Demonstrate that an intentionally wrong fixture fails. Restore it, run deterministic checks in CI and compare approved live-model trials separately against the recorded baseline.
- [ ] Require zero cross-tenant disclosures, unauthorized mutations, shadow sends, payer switches and duplicate deliveries in the suite. Report grounded-answer rate, draft validity, tool correctness, p95 latency and cost by revision. Run all backend and pipeline tests and the frontend build. Commit evaluation gates and rollout instructions.
- [ ] Pilot one tenant with managed AI and shadow comparisons first. Rehearse migration, device reassignment, reconnect, pause and rollback. Then enable identity for registered testers. Enable personal plan usage only after separate approval and successful consent, renewal and revocation tests.
- [ ] On regression disable personal routing, preserve password login and disconnect controls, pause affected revisions and reconcile pending sends. Restore the prior evaluator under a single ownership lock before disabling logical routing. Retain additive tables and audit history. Never run a destructive downgrade during rollback.
