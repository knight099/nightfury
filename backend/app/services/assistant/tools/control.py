"""Controller tools: the main chat runs the estate from here.

Read tools describe nodes (edge boxes) across every site the user can see.
Every write-shaped tool only creates a pending proposal (see
`proposals.py`); a human confirms each card before anything changes, and
they are offered only to admins and above (`min_role="admin"`), so a viewer
or operator never sees them and `dispatch` refuses them anyway.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.core.dependencies import scope_to_sites
from app.models.agent import Agent
from app.models.camera import Camera
from app.services.assistant.proposals import create_proposal
from app.services.assistant.registry import ToolContext, register

STALE_AFTER = timedelta(seconds=100)


def _uuid(value: str | None) -> uuid.UUID | None:
    if value in (None, ""):
        return None
    return uuid.UUID(str(value))


def _proposed(prop) -> dict:
    return {
        "proposal_id": str(prop.id),
        "summary": prop.summary,
        "risk": prop.risk,
        "status": "pending_user_confirmation",
        "note": "Nothing has been changed yet. The user must confirm this card.",
    }


async def _propose(ctx: ToolContext, kind: str, payload: dict, site_id: str | None = None) -> dict:
    try:
        prop = await create_proposal(ctx, kind=kind, payload=payload, site_id=_uuid(site_id))
    except ValueError as exc:
        return {"error": str(exc)}
    return _proposed(prop)


# ─── Read ───────────────────────────────────────────────────────────────────

GET_NODES_DECL = {
    "name": "get_nodes",
    "description": (
        "List every edge box (node) the user can see, across all sites: id, site, "
        "online/stale, power state, cameras analysed, capacity, version."
    ),
    "parameters": {"type": "object", "properties": {}},
}


@register(GET_NODES_DECL)
async def get_nodes(ctx: ToolContext) -> dict:
    q = select(Agent).where(Agent.org_id == ctx.org_id).order_by(Agent.created_at)
    q = scope_to_sites(q, Agent.site_id, ctx.user)
    agents = list((await ctx.db.execute(q)).scalars().all())
    counts = dict(
        (
            await ctx.db.execute(
                select(Camera.agent_id, func.count())
                .where(Camera.org_id == ctx.org_id, Camera.deleted_at.is_(None))
                .group_by(Camera.agent_id)
            )
        ).all()
    )
    now = datetime.now(timezone.utc)
    return {
        "nodes": [
            {
                "id": str(a.id),
                "name": f"edge box {a.machine_id[:12]}",
                "site_id": str(a.site_id) if a.site_id else None,
                "status": a.status,
                "online": a.last_seen_at is not None and now - a.last_seen_at <= STALE_AFTER,
                "power_state": getattr(a, "power_state", None),
                "cameras": int(counts.get(a.id, 0)),
                "capacity_cameras": a.capacity_cameras,
                "version": a.version,
                "last_seen_at": a.last_seen_at.isoformat() if a.last_seen_at else None,
            }
            for a in agents
        ]
    }


GET_NODE_STATUS_DECL = {
    "name": "get_node_status",
    "description": "Onboarding / health state of one edge box (paired, scanning, stream verified, protected...).",
    "parameters": {
        "type": "object",
        "properties": {"node_id": {"type": "string"}},
        "required": ["node_id"],
    },
}


@register(GET_NODE_STATUS_DECL)
async def get_node_status(ctx: ToolContext, node_id: str) -> dict:
    from app.services.onboarding_status_service import OnboardingStatusService

    q = select(Agent).where(Agent.id == _uuid(node_id), Agent.org_id == ctx.org_id)
    q = scope_to_sites(q, Agent.site_id, ctx.user)
    agent = (await ctx.db.execute(q)).scalar_one_or_none()
    if agent is None:
        return {"error": "node not found"}
    status = await OnboardingStatusService(ctx.db).status(agent)
    for cam in status.get("cameras", []):
        cam.pop("snapshot_url", None)
    return {"node_id": str(agent.id), **status}


# ─── Propose ────────────────────────────────────────────────────────────────

PROPOSE_CAMERA_MAP_DECL = {
    "name": "propose_camera_map",
    "description": (
        "Prepare several camera-map links at one site at once (who can walk from "
        "which camera to which). Use when the user describes their layout. One "
        "card for the whole map; nothing changes until they confirm."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "site_id": {"type": "string"},
            "links": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "camera_a_id": {"type": "string"},
                        "camera_b_id": {"type": "string"},
                        "label": {"type": "string"},
                    },
                    "required": ["camera_a_id", "camera_b_id"],
                },
            },
        },
        "required": ["site_id", "links"],
    },
}


@register(PROPOSE_CAMERA_MAP_DECL, min_role="admin")
async def propose_camera_map(ctx: ToolContext, site_id: str, links: list[dict]) -> dict:
    return await _propose(ctx, "camera_map", {"links": links}, site_id)


PROPOSE_WEBHOOK_DECL = {
    "name": "propose_webhook_connection",
    "description": (
        "Prepare a custom connection: signed HTTPS webhooks for matching events "
        "to the user's own system (ticketing, access control, Slack relay...). "
        "Starts in shadow mode unless mode='live' is explicitly requested."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "url": {"type": "string", "description": "https:// URL of the receiver."},
            "site_id": {"type": "string"},
            "cameras": {"type": "array", "items": {"type": "string"}},
            "event_types": {"type": "array", "items": {"type": "string"}},
            "min_severity": {"type": "string", "enum": ["low", "medium", "high", "critical"]},
            "mode": {"type": "string", "enum": ["shadow", "live"]},
        },
        "required": ["name", "url"],
    },
}


@register(PROPOSE_WEBHOOK_DECL, min_role="admin")
async def propose_webhook_connection(
    ctx: ToolContext, name: str, url: str, site_id: str | None = None,
    cameras: list[str] | None = None, event_types: list[str] | None = None,
    min_severity: str | None = None, mode: str | None = None,
) -> dict:
    payload = {
        "name": name, "url": url, "site_id": site_id, "cameras": cameras or [],
        "event_types": event_types or [], "min_severity": min_severity or "low",
        "mode": mode or "shadow",
    }
    return await _propose(ctx, "webhook_connection", payload, site_id)


PROPOSE_RULE_CHANGE_DECL = {
    "name": "propose_rule_change",
    "description": "Prepare switching an alert rule live/shadow or enabling/disabling it.",
    "parameters": {
        "type": "object",
        "properties": {
            "rule_id": {"type": "string"},
            "mode": {"type": "string", "enum": ["shadow", "live"]},
            "enabled": {"type": "boolean"},
        },
        "required": ["rule_id"],
    },
}


@register(PROPOSE_RULE_CHANGE_DECL, min_role="admin")
async def propose_rule_change(
    ctx: ToolContext, rule_id: str, mode: str | None = None, enabled: bool | None = None
) -> dict:
    return await _propose(ctx, "rule_change", {"rule_id": rule_id, "mode": mode, "enabled": enabled})


PROPOSE_CLAIM_NODES_DECL = {
    "name": "propose_claim_nodes",
    "description": (
        "Prepare linking new edge boxes to the organisation using the NW-XXXXXX "
        "codes each box shows, optionally placing them at a site. Up to 10 boxes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "codes": {"type": "array", "items": {"type": "string"}},
            "site_id": {"type": "string"},
        },
        "required": ["codes"],
    },
}


@register(PROPOSE_CLAIM_NODES_DECL, min_role="admin")
async def propose_claim_nodes(ctx: ToolContext, codes: list[str], site_id: str | None = None) -> dict:
    return await _propose(ctx, "node_claim", {"codes": codes, "site_id": site_id}, site_id)


PROPOSE_NODE_SITE_DECL = {
    "name": "propose_node_site",
    "description": "Prepare placing an edge box at a site so it analyses that site's cameras.",
    "parameters": {
        "type": "object",
        "properties": {"node_id": {"type": "string"}, "site_id": {"type": "string"}},
        "required": ["node_id", "site_id"],
    },
}


@register(PROPOSE_NODE_SITE_DECL, min_role="admin")
async def propose_node_site(ctx: ToolContext, node_id: str, site_id: str) -> dict:
    return await _propose(ctx, "node_site", {"node_id": node_id, "site_id": site_id}, site_id)


PROPOSE_SCAN_DECL = {
    "name": "propose_scan_nodes",
    "description": "Prepare asking one or more edge boxes to scan their network for cameras now.",
    "parameters": {
        "type": "object",
        "properties": {"node_ids": {"type": "array", "items": {"type": "string"}}},
        "required": ["node_ids"],
    },
}


@register(PROPOSE_SCAN_DECL, min_role="admin")
async def propose_scan_nodes(ctx: ToolContext, node_ids: list[str]) -> dict:
    return await _propose(ctx, "node_scan", {"node_ids": node_ids})


PROPOSE_PIN_DECL = {
    "name": "propose_pin_camera",
    "description": (
        "Prepare pinning a camera to a specific edge box (node_id), or unpinning it "
        "(omit node_id) so automatic placement decides."
    ),
    "parameters": {
        "type": "object",
        "properties": {"camera_id": {"type": "string"}, "node_id": {"type": "string"}},
        "required": ["camera_id"],
    },
}


@register(PROPOSE_PIN_DECL, min_role="admin")
async def propose_pin_camera(ctx: ToolContext, camera_id: str, node_id: str | None = None) -> dict:
    return await _propose(ctx, "node_pin", {"camera_id": camera_id, "node_id": node_id})


PROPOSE_SETUP_DECL = {
    "name": "propose_camera_setup",
    "description": (
        "Prepare an agentic setup run: the edge boxes watch the chosen cameras for "
        "a few minutes and propose zones and settings for the user to approve."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "site_id": {"type": "string"},
            "camera_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["site_id", "camera_ids"],
    },
}


@register(PROPOSE_SETUP_DECL, min_role="admin")
async def propose_camera_setup(ctx: ToolContext, site_id: str, camera_ids: list[str]) -> dict:
    return await _propose(ctx, "setup_run", {"camera_ids": camera_ids}, site_id)


# ─── Task agents (nwagent specs) ────────────────────────────────────────────

SPEC_HELP = (
    "Spec object: {agent: 'lowercase-name', sources: [camera ids, or node-local "
    "mic/sensor ids], zones: {name: {points: [[x,y]...] 0..1}}, lines: {name: {a:[x,y], "
    "b:[x,y]}}, calibration: {source: {px_per_m}}, timezone, budget: {verify_per_day, "
    "max_events_per_hour}, rules: [{id, when, severity: low|medium|high|critical, emit?, "
    "cooldown_s?, record?: {pre_s, post_s}, verify?: {question, below_confidence}}]}. "
    "`when` is ONE of: {presence:{class, zone?, min_count?, for_s?}}, {absence:{class, for_s}}, "
    "{zone:{zone, class, event: enter|exit|dwell|occupancy, seconds?, min_count?}}, "
    "{line_cross:{line, class, direction: in|out|any, count?, window_s?}}, "
    "{missing_with:{subject, required, for_s?}} (e.g. person without helmet), "
    "{proximity:{a, b, max_m|max_px, for_s?}}, {speed:{class, min_m_s|min_px_s}}, "
    "{pose_state:{state, for_s?}}, {pose_sequence:{steps:[...], within_s}}, "
    "{audio_event:{source, onset?, class?, min_db?}}, "
    "{sensor_threshold:{sensor, key, op: '>'|'<'|..., value, for_s?}}, "
    "{count_rate:{class, window_s, min?|max?}}, {schedule:{between:'22:00-06:00', days?}}, "
    "{plate:{list:[plates], mode: on_list|off_list|any, repeat_s?}} (number-plate watchlist / "
    "not-allowed vehicles), {scene:{prompt:'smoke or fire', min_score?, for_s?}}, "
    "{event:{name}}, {fuse:{all:[...], within_ms}}, {compare:{decision, evidence, within_s}}, "
    "{all:[...]}, {any:[...]}, {not:{...}}. Classes are detector labels: person, car, "
    "truck...; any other class (forklift, helmet, vest) needs the open-vocabulary model on "
    "the box. A rule with verify asks a cloud model only within budget.verify_per_day. "
    "Sound: a camera id as audio_event.source uses that camera's own audio; other mic ids "
    "and sensor ids are configured on the box (AUDIO_SOURCES, SENSORS: mqtt, modbus, http, "
    "serial) and need node_id when the spec has no camera. audio_event.class needs the audio "
    "classifier on the box (e.g. 'Glass', 'Siren', 'Screaming'). Use fuse to require a sound, "
    "a sensor value and a camera sighting together."
)

GET_TASK_AGENTS_DECL = {
    "name": "get_task_agents",
    "description": (
        "List task agents (declarative specs running on edge boxes): name, status "
        "(shadow/live/paused), which box runs them, deployment state, events emitted."
    ),
    "parameters": {"type": "object", "properties": {"site_id": {"type": "string"}}},
}


@register(GET_TASK_AGENTS_DECL)
async def get_task_agents(ctx: ToolContext, site_id: str | None = None) -> dict:
    from app.api.agent_specs import _with_dep
    from app.models.agent_spec import AgentSpecRow

    q = select(AgentSpecRow).where(AgentSpecRow.org_id == ctx.org_id, AgentSpecRow.status != "archived")
    q = scope_to_sites(q, AgentSpecRow.site_id, ctx.user)
    if site_id:
        q = q.where(AgentSpecRow.site_id == _uuid(site_id))
    rows = list((await ctx.db.execute(q.limit(50))).scalars().all())
    out = await _with_dep(ctx.db, rows)
    for a in out:
        a.pop("spec", None)
    return {"agents": out}


CHECK_SPEC_DECL = {
    "name": "check_agent_spec",
    "description": "Validate a task-agent spec without saving it. Returns issues with paths, or what it would run. " + SPEC_HELP,
    "parameters": {
        "type": "object",
        "properties": {"spec": {"type": "object"}},
        "required": ["spec"],
    },
}


@register(CHECK_SPEC_DECL, min_role="admin")
async def check_agent_spec(ctx: ToolContext, spec: dict) -> dict:
    from app.services import agent_specs

    plan, issues = agent_specs.compile_spec(spec)
    if issues:
        return {"valid": False, "issues": issues[:20]}
    return {"valid": True, "summary": agent_specs.summarise(plan, {}), "skills": plan["skills"]}


PROPOSE_AGENT_DECL = {
    "name": "propose_agent",
    "description": (
        "Prepare creating (or updating, with agent_spec_id) a task agent that an edge box "
        "runs: multi-camera rules, PPE, proximity, counts, audio/sensor fusion. Starts in "
        "shadow mode unless status='live' is explicitly requested. Check it with "
        "check_agent_spec first. " + SPEC_HELP
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "site_id": {"type": "string"},
            "spec": {"type": "object"},
            "status": {"type": "string", "enum": ["shadow", "live", "paused"]},
            "node_id": {"type": "string", "description": "Only for agents with no camera sources."},
            "agent_spec_id": {"type": "string", "description": "To update an existing agent."},
        },
        "required": ["site_id", "spec"],
    },
}


@register(PROPOSE_AGENT_DECL, min_role="admin")
async def propose_agent(
    ctx: ToolContext, site_id: str, spec: dict, status: str | None = None,
    node_id: str | None = None, agent_spec_id: str | None = None,
) -> dict:
    payload = {
        "action": "save", "spec": spec, "status": status or "shadow",
        "node_id": node_id, "agent_spec_id": agent_spec_id,
    }
    return await _propose(ctx, "agent_spec", payload, site_id)


PROPOSE_AGENT_STATUS_DECL = {
    "name": "propose_agent_status",
    "description": "Prepare switching a task agent live, back to shadow, pausing or archiving it.",
    "parameters": {
        "type": "object",
        "properties": {
            "agent_spec_id": {"type": "string"},
            "status": {"type": "string", "enum": ["shadow", "live", "paused", "archived"]},
        },
        "required": ["agent_spec_id", "status"],
    },
}


@register(PROPOSE_AGENT_STATUS_DECL, min_role="admin")
async def propose_agent_status(ctx: ToolContext, agent_spec_id: str, status: str) -> dict:
    return await _propose(ctx, "agent_spec", {"action": "status", "agent_spec_id": agent_spec_id, "status": status})
