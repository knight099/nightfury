# ChatGPT account linking and logical agents

**Status** Proposed on 2026-12-12 against [PR #10 at 015bc25](https://github.com/knight099/nightfury/tree/015bc2560ee38174d723459af3d7e6707db8eef2). See the [implementation plan](../plans/2026-12-12-openai-logical-agents.md) for rollout and tests. This proposal changes no running services.

## Product decision

A user creates a named task once, assigns cameras, tests the result and publishes a revision. The task keeps its history when a camera moves to another box. The user can sign in with ChatGPT and separately authorize eligible interactive AI requests. Monitoring continues if that person signs out, disconnects or leaves the organization.

For example, an owner creates **Loading bay activity** for two cameras at one site. They ask for a daily activity summary, inspect a draft against yesterday’s events and enable silent testing. An admin reviews the scope and recipients before publishing. An operator can ask what happened and follow references to matching events. Replacing the box changes the device timeline. It preserves the task, its approvals and its runs.

This extends the [simple plan](2026-12-12-simple-plan.md) with a versioned task definition and an accountable runtime. The [universal design](2026-12-12-universal-multi-agent-architecture-design.md) remains a reference. Start with one bounded assistant and many independently configured tasks. Defer model-to-model delegation until evaluations show a measurable benefit.

## Current implementation and migration boundaries

| Checked code | Existing behavior | Decision |
| --- | --- | --- |
| [Agent](../../../backend/app/models/agent.py), [agent scope](../../../backend/app/services/agent_scope.py), [directory](../../../frontend/src/app/app/agents/page.tsx) | Agent means an edge device. Older events infer a source from current placement. | Preserve `agents`, `agent_id`, pairing, device tokens and `/app/agents/[id]`. Label these Devices. Use `logical_agent_id` and `/app/automations` for the new AI Agents directory. |
| [Camera](../../../backend/app/models/camera.py), [rules](../../../backend/app/models/alert_rule.py), [dispatcher](../../../backend/app/services/action_dispatcher.py) | Cameras own zones and step sequences. Rules own matching and delivery. Postgres queues actions. | Share camera processing and reuse rule evaluation and delivery. A logical edit must never silently replace another task’s camera settings. |
| [Chat](../../../backend/app/api/chat.py), [assistant loop](../../../backend/app/services/assistant/loop.py), [workflow editor](../../../frontend/src/components/cameras/SequenceEditor.tsx) | Device chat receives 25 recent events. The separate assistant selects tools for up to five iterations. The editor saves a camera sequence and optional rule separately. | Preserve device chat. Give task chat explicit scope, time-range retrieval and a transactional draft review path. |
| [Authentication](../../../backend/app/api/auth.py), [sessions](../../../backend/app/core/sessions.py), [store](../../../frontend/src/lib/store.ts) | Password login issues an opaque local session backed by Redis. | Keep the local user, roles and session lifecycle. Keep all OpenAI credentials outside the persisted browser store. |
| [Vision proxy](../../../backend/app/services/openai_vision.py), [edge routing](../../../agent/pipeline/vision_router.py) | A backend-managed key uses Chat Completions for vision. Gemini handles assistant and workflow compilation. | Give user-authorized Responses requests their own adapter and credential boundary. Never send delegated credentials to the configurable vision base URL. |

## Trust and billing boundaries

| Choice | Authorization | Eligible work | Failure behavior |
| --- | --- | --- | --- |
| Local account or ChatGPT identity | Local session after verified login | Access allowed by current Nightwatch role and sites | Preserve password recovery and existing session revocation |
| My ChatGPT plan | Explicit grant for the current person and organization, if approved | User-initiated text questions and workflow drafts only in v1 | Show reconnect, quota or unsupported capability. Require explicit selection before switching payer |
| Organization-managed AI | Organization policy and server credentials | Approved interactive requests, scheduled summaries and existing background workloads | Apply configured budget and provider policy. Keep deterministic tasks running when AI is unavailable |

**Commercial availability is an external dependency.** Check [OAuth apps](https://platform.openai.com/oauth-apps) and [request a client ID](https://developers.openai.com/siwc/request-client-id). If necessary, use the [interest form](https://openai.com/form/sign-in-with-chatgpt-interest/) and request both sign-in and plan usage. Confirm approved scopes, eligible plans, workspace controls, models, request contract and renewal rules before enabling either capability. Use separate staging and production clients. The open-source flow is a separate distribution option and requires its own eligibility review.

Ordinary OpenAI API calls remain separately billed. A verified login alone grants no inference allowance. Never collect ChatGPT passwords, session cookies or personal API keys. No personal grant may fund other users, impersonation, an edge device, unattended inference, scheduled jobs or automatic retries after consent ends.

### Account and consent flow

1. **Link first.** An active user reauthenticates in Settings → AI providers. The backend creates a five-minute, one-use Redis transaction bound to a browser cookie, intent, original session for linking, organization and allowlisted return route. Use authorization code with PKCE S256, random state and nonce. Request identity scopes `openid profile email` only for identity.
2. Use the [website integration](https://developers.openai.com/siwc/website) and pinned OpenID discovery at `https://auth.openai.com/.well-known/openid-configuration`. Register exact HTTPS callbacks. Exchange codes server-side using the registered client authentication method. Verify signature, permitted algorithm, issuer, audience, authorized party where applicable, expiry, nonce and subject. Reject replay and mismatched browser sessions.
3. Map the unique tuple `(issuer, client_id, sub)` to a local user. Require explicit confirmation for linking. Never merge by matching email. An unknown sign-in returns to local login or invitation. Disabled users, mandatory password changes, revoked memberships and role restrictions still apply. Prevent unlinking the last login method.
4. Finish through a browser-bound, one-use exchange with the local session service. Use a same-origin callback proxy and a Secure, HttpOnly, SameSite=Lax transaction cookie. Redirect to a clean URL and redeem via POST. Exclude callback queries and credentials from logs and analytics. Only the existing local session response reaches frontend auth state.
5. **Use my ChatGPT plan** starts separate consent. Verify the same identity, requested audience and actual granted scopes. Store encrypted grant material with key version, expiry, consent timestamp, organization and user. Serialize refresh and rotate credentials atomically. On disconnect, block new calls immediately, revoke upstream where supported and erase local secrets. Identity unlink also disconnects dependent grants. Quota exhaustion alone preserves the link.
6. Display payer, data shared, last use and connection health. Before each call, recheck user, scope, policy, entitlement and budget. Send only authorized event summaries and relevant conversation turns. Never send raw camera media through personal grants in v1. Distinguish local estimates from provider-reported usage and remaining allowance.

Follow the [quickstart](https://developers.openai.com/siwc/quickstart) and [user controls](https://help.openai.com/en/articles/20001542). The [preview contract](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations) documents streamed Responses with `store: false`, array input and limited fields. Verify the approved commercial contract independently. Disable any unsupported features. A user can decline plan sharing and still sign in.

## Logical agent architecture

```mermaid
flowchart LR
    UI[Agent page] --> API[Session and site authorization]
    API --> Assistant[Bounded assistant]
    Assistant --> Router[Provider and payer policy]
    Router --> Managed[Organization AI]
    Router --> Personal[Authorized interactive Responses]
    Assistant --> Draft[Validated proposal]
    Draft --> Approval[Human review]
    Approval --> Revision[Published revision]
    Devices[Edge devices] --> Events[Event ingest]
    Events --> Runtime[Deterministic evaluator]
    Revision --> Runtime
    Runtime --> Runs[Run and evidence ledger]
    Runs --> Queue[Existing action queue]
    Runs --> API
```

### Data ownership

- **Logical agent** belongs to one organization and one site in v1. Store name, creator, accountable owner, status and active revision. Multiple tasks can use the same camera. The camera and device assignment remain independent. An owner leaving triggers reassignment review and revokes their personal grants.
- **Immutable revision** contains a schema version, goal, camera IDs, validated conditions, schedule with site time zone, tool allowlist, action policy, budget and model policy. Include normalized content hash, parent revision, author and approval record. Keep credentials and personal grant IDs out of revisions. Use optimistic concurrency for edits.
- **Bindings** link revisions to camera sources and existing alert rules. Backfill eligible rules once using a unique legacy rule reference. Preserve enabled state, live or shadow mode, contacts, cooldowns and history. Leave ambiguous, organization-wide and cross-site rules operational in the legacy UI pending review. Never create a second delivery path. A shared camera sequence change requires a separate impact preview and approval. Reject incompatible requirements until the edge protocol supports isolated sequences.
- **Run** pins one revision, trigger, execution identity and immutable evidence links. One event can support several runs. Historical task attribution comes from these links. Keep unknown legacy provenance explicit. Store per-step tool, duration, result code, model, usage, cost estimate, approval and redacted failure details. Exclude secrets, raw prompts, media and hidden reasoning.
- **Memory** separates transient run state, user conversations, task history and reviewed knowledge. Bind conversation identity to user, organization and logical agent via a dedicated relation. Reapply current access on every read, including history. Use indexed date and source queries first. Add opt-in document retrieval only after measuring gaps. Respect deletion and retention across summaries and derived data. Feedback feeds reviewed evaluations.

### Execution and safety

Draft → validated → replayed → shadow → active → paused → archived. Publishing checks the expected revision and current authorization, then switches the active pointer in one transaction. Rollback republishes a prior definition as a new revision. Replays use recorded inputs and simulated tools. Shadow runs record intended effects with delivery disabled. Pausing stops new work and holds pending effects for explicit disposition.

For interactive tasks, allow at most five model rounds, ten tool calls and 30 seconds per turn initially. Meter each call, bound result size, detect repeated calls and return explicit incomplete results. Resolve organization, site, task and allowed tools on the server. Treat retrieved content as untrusted. Cite evidence and query range, distinguish missing data from empty results and ask for clarification when scope is ambiguous.

Read tools may retrieve scoped events and health. Write tools create expiring proposals only. Show the diff, affected sources, side effects, recipients and payer before approval. Revalidate all targets, version, actor and expiry at apply time. Share one command service with manual edits. Lock the proposal, persist the result once and audit the actor. Only authorized admins can publish. Operators and viewers retain existing read limits. Superadmins must explicitly select a tenant for changes.

Use stable source IDs across offline retries, durable run uniqueness and unique action keys. Keep a single Postgres transaction for accepted events, runs and queued effects. Redis cooldowns are advisory where a rollback could otherwise lose work. Resume interrupted work through leases. Retry transient errors with bounded backoff. Reconcile ambiguous sends before retrying providers without idempotency support. Host polling, scheduling and device connections on persistent infrastructure. Preserve the [existing rollout constraints](../../workspace-rollout.md).

## Release criteria

A test tenant must demonstrate two tasks on one camera, a task spanning two cameras, reassignment, separate user grants, loss of consent, concurrent approval, replay and rollback. Require zero cross-scope results, unapproved writes, silent payer changes and duplicate deliveries in the release suite. Track grounded answers, tool selection, draft validity, cost and latency by revision. Keep the current deterministic monitoring path available throughout rollout.

Design references include [OpenAI’s guide to building agents](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf), [agent evaluations](https://developers.openai.com/api/docs/guides/agent-evals) and [Anthropic’s workflow patterns](https://www.anthropic.com/engineering/building-effective-agents).
