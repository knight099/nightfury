"""Proposal service: the assistant's entire write path.

Nothing in this module writes to `alert_rules` or `camera_connections`. A
proposal is a row in `assistant_proposals` (Task 1) describing a change the
assistant wants to make; only a human applying it — via `apply_proposal`,
called from an authenticated API route, never from a tool — turns that into
a real row. See `backend/app/services/assistant/tools/propose.py` for the
tool-facing side of this, which only ever calls `create_proposal`.
"""

import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import func, select

from app.core.dependencies import require_role, scope_to_sites
from app.core.egress import check_url_syntax
from app.models.camera import Camera
from app.models.camera_connection import CameraConnection
from app.services.alert_policy import create_authorized_rule
from app.models.proposal import Proposal
from app.models.site import Site
from app.schemas.alert import CreateAlertRuleRequest
from app.schemas.journey import CreateConnectionRequest
from app.models.agent import Agent
from app.models.alert_rule import AlertRule
from app.services.assistant import guardrails
from app.services.assistant.registry import ToolContext
from app.services.journeys import normalise_pair

PROPOSAL_TTL = timedelta(hours=24)


ASSISTANT_CHANNELS = {"email", "whatsapp", "webhook", "sms", "call", "siren"}
LOUD_CHANNELS = {"call", "siren", "webhook"}


class AssistantAlert(CreateAlertRuleRequest):
    """Limit the assistant to the channels and fields offered by its tool.

    New rules start in shadow mode unless the model explicitly asks for live:
    a shadow rule matches and records but never delivers, so a rule drafted
    in chat can be watched for a few days before it wakes anyone up.
    """

    mode: Literal["live", "shadow"] = "shadow"

    @model_validator(mode="after")
    def check_delivery(self):
        channels = set(self.notify_channels)
        if not channels or not channels <= ASSISTANT_CHANNELS:
            raise ValueError("Unsupported channel")
        if self.escalation or self.webhook_url or not 1 <= len(self.notify_contacts) <= 10:
            raise ValueError("Choose one to ten direct recipients")
        for contact in self.notify_contacts:
            value = contact.get("value")
            if (contact.get("type") not in self.notify_channels
                    or not isinstance(value, str) or not value.strip()
                    or len(value) > 512 or not value.isprintable()):
                raise ValueError("Invalid recipient")
            if contact["type"] == "webhook":
                check_url_syntax(value)
        if self.time_window and not all(isinstance(self.time_window.get(k), str) for k in ("start", "end")):
            raise ValueError("Invalid time window")
        if self.min_severity not in ("low", "medium", "high", "critical") or self.cooldown_seconds < 0:
            raise ValueError("Invalid severity or cooldown")
        return self


class MapLink(BaseModel):
    camera_a_id: uuid.UUID
    camera_b_id: uuid.UUID
    label: str | None = Field(default=None, max_length=80)


class CameraMapProposal(BaseModel):
    links: list[MapLink] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def no_self_links(self):
        if any(link.camera_a_id == link.camera_b_id for link in self.links):
            raise ValueError("A camera cannot connect to itself")
        return self


class WebhookConnection(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=8, max_length=512)
    site_id: uuid.UUID | None = None
    cameras: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    event_types: list[str] = Field(default_factory=list, max_length=40)
    min_severity: Literal["low", "medium", "high", "critical"] = "low"
    mode: Literal["live", "shadow"] = "shadow"

    @field_validator("url")
    @classmethod
    def https_only(cls, v: str) -> str:
        if not v.startswith("https://") or not v.isprintable():
            raise ValueError("Webhook URL must be https")
        check_url_syntax(v)
        return v

    def as_alert(self) -> AssistantAlert:
        return AssistantAlert(
            name=self.name, site_id=self.site_id, cameras=self.cameras,
            event_types=self.event_types, min_severity=self.min_severity,
            notify_channels=["webhook"],
            notify_contacts=[{"type": "webhook", "value": self.url}],
            mode=self.mode,
        )


class RuleChange(BaseModel):
    rule_id: uuid.UUID
    mode: Literal["live", "shadow"] | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def something(self):
        if self.mode is None and self.enabled is None:
            raise ValueError("Nothing to change")
        return self


_CODE = re.compile(r"^(NW-)?[0-9A-Z]{4,8}$")


class NodeClaim(BaseModel):
    codes: list[str] = Field(min_length=1, max_length=10)
    site_id: uuid.UUID | None = None

    @field_validator("codes")
    @classmethod
    def codes_ok(cls, v: list[str]) -> list[str]:
        out = []
        for code in v:
            c = code.strip().upper()
            if not _CODE.match(c):
                raise ValueError("Pairing codes look like NW-123456")
            out.append(c.removeprefix("NW-"))
        if len(set(out)) != len(out):
            raise ValueError("Duplicate pairing code")
        return out


class NodeSite(BaseModel):
    node_id: uuid.UUID
    site_id: uuid.UUID


class NodeScan(BaseModel):
    node_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)


class NodePin(BaseModel):
    camera_id: uuid.UUID
    node_id: uuid.UUID | None = None


class SetupRunProposal(BaseModel):
    camera_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)


class AgentSpecProposal(BaseModel):
    """Create/update a task agent, or change its status."""

    action: Literal["save", "status"] = "save"
    spec: dict | None = None
    status: Literal["shadow", "live", "paused", "archived"] = "shadow"
    node_id: uuid.UUID | None = None
    agent_spec_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def shape(self):
        if self.action == "save":
            if self.spec is None:
                raise ValueError("spec is required")
            if self.status == "archived":
                raise ValueError("save with shadow, live or paused")
        elif self.agent_spec_id is None:
            raise ValueError("agent_spec_id is required")
        return self


_SCHEMAS = {
    "alert_rule": AssistantAlert,
    "camera_connection": CreateConnectionRequest,
    "camera_map": CameraMapProposal,
    "webhook_connection": WebhookConnection,
    "rule_change": RuleChange,
    "node_claim": NodeClaim,
    "node_site": NodeSite,
    "node_scan": NodeScan,
    "node_pin": NodePin,
    "setup_run": SetupRunProposal,
    "agent_spec": AgentSpecProposal,
}

# Kinds that need a site on the proposal row.
_NEEDS_SITE = {"camera_connection", "camera_map", "setup_run"}
# agent_spec "save" needs a site too (checked in create_proposal).


def proposal_risk(kind: str, payload: dict) -> str:
    """What confirming this can set in motion, shown on the card."""
    if kind == "alert_rule":
        if payload.get("mode") == "live":
            loud = set(payload.get("notify_channels") or []) & LOUD_CHANNELS
            return "high" if loud else "medium"
        return "low"
    if kind == "webhook_connection":
        return "high" if payload.get("mode") == "live" else "medium"
    if kind == "rule_change":
        return "high" if payload.get("mode") == "live" or payload.get("enabled") else "medium"
    if kind in ("node_claim", "setup_run", "node_site"):
        return "medium"
    if kind == "agent_spec":
        if payload.get("status") == "live":
            return "high"
        return "low" if payload.get("action") == "status" else "medium"
    return "low"


def _recipient_summary(contacts: list[dict]) -> str:
    recipients = ", ".join(f"{c['type']} ({c['value']})" for c in contacts)
    return f"Recipients: {recipients}."


def render_summary(kind: str, payload: dict, names: dict[str, str]) -> str:
    """Build the confirm-card sentence from the payload.

    Never model-generated. If the model wrote this string, the sentence and
    the payload would be two independent artifacts that can disagree — the
    card could read "notify on critical events at the Back Door" while the
    payload writes a rule for a different camera. The user confirms the
    sentence; the system executes the payload. Templating from the payload
    makes that divergence structurally impossible.
    """
    if kind == "camera_connection":
        a = names.get(str(payload["camera_a_id"]), "a camera")
        b = names.get(str(payload["camera_b_id"]), "a camera")
        label = payload.get("label")
        via = f" via {label}" if label else ""
        return f"Connect {a} to {b} on the camera map{via}."

    if kind == "alert_rule":
        sev = payload.get("min_severity", "low")
        cams = payload.get("cameras") or []
        where = (
            ", ".join(names.get(str(c), "a camera") for c in cams)
            if cams
            else "all cameras"
        )
        channels = ", ".join(payload.get("notify_channels") or []) or "no channels"
        recipients = _recipient_summary(payload.get("notify_contacts", []))
        window = payload.get("time_window")
        when = f" between {window['start']} and {window['end']}" if window else ""
        mode = (
            "Starts LIVE: it will deliver immediately. "
            if payload.get("mode") == "live"
            else "Starts in shadow mode: it records matches but sends nothing until you switch it live. "
        )
        return (
            f"Create alert rule \"{payload['name']}\": notify via {channels} "
            f"on {sev}-or-higher events at {where}{when}. {mode}{recipients}"
        )

    site = names.get(str(payload.get("site_id")), "this site") if payload.get("site_id") else None

    if kind == "camera_map":
        links = payload["links"]
        parts = []
        for link in links:
            a = names.get(str(link["camera_a_id"]), "a camera")
            b = names.get(str(link["camera_b_id"]), "a camera")
            parts.append(f"{a} ↔ {b}" + (f" ({link['label']})" if link.get("label") else ""))
        where = f" at {site}" if site else ""
        return f"Draw {len(links)} link{'s' if len(links) != 1 else ''} on the camera map{where}: " + "; ".join(parts) + "."

    if kind == "webhook_connection":
        parsed = urlsplit(payload["url"])
        cams = payload.get("cameras") or []
        where = ", ".join(names.get(str(c), "a camera") for c in cams) if cams else (site or "all cameras")
        types = ", ".join(payload.get("event_types") or []) or "all event types"
        mode = "LIVE: events start leaving for this address as soon as you confirm." if payload.get("mode") == "live" \
            else "Shadow mode: nothing is sent until you switch it live."
        return (
            f"Connect \"{payload['name']}\": send signed webhooks to {parsed.netloc}{parsed.path} "
            f"for {payload.get('min_severity', 'low')}-or-higher {types} at {where}. {mode}"
        )

    if kind == "rule_change":
        rule = names.get(str(payload["rule_id"]), "an alert rule")
        changes = []
        if payload.get("mode") == "live":
            changes.append("switch it LIVE (it will start delivering)")
        elif payload.get("mode") == "shadow":
            changes.append("switch it to shadow (record only, deliver nothing)")
        if payload.get("enabled") is True:
            changes.append("enable it")
        elif payload.get("enabled") is False:
            changes.append("disable it")
        return f"Change {rule}: " + " and ".join(changes) + "."

    if kind == "node_claim":
        codes = ", ".join(f"NW-{c}" for c in payload["codes"])
        where = f" and place {'them' if len(payload['codes']) > 1 else 'it'} at {site}" if site else ""
        n = len(payload["codes"])
        return f"Link {n} edge box{'es' if n != 1 else ''} ({codes}) to your organisation{where}."

    if kind == "node_site":
        node = names.get(str(payload["node_id"]), "an edge box")
        return f"Place {node} at {site or 'a site'}. Cameras at that site can then be analysed by it."

    if kind == "node_scan":
        nodes = ", ".join(names.get(str(n), "an edge box") for n in payload["node_ids"])
        return f"Ask {nodes} to scan the local network for cameras now."

    if kind == "node_pin":
        cam = names.get(str(payload["camera_id"]), "a camera")
        if payload.get("node_id"):
            node = names.get(str(payload["node_id"]), "an edge box")
            return f"Pin {cam} to {node}. Automatic placement will never move it."
        return f"Unpin {cam} and return it to automatic placement."

    if kind == "setup_run":
        cams = payload["camera_ids"]
        return (
            f"Start agentic setup on {len(cams)} camera{'s' if len(cams) != 1 else ''} at {site or 'this site'}: "
            + ", ".join(names.get(str(c), "a camera") for c in cams)
            + ". Each camera spends one AI call from today's budget; nothing is configured until you approve the results."
        )

    if kind == "agent_spec":
        if payload.get("action") == "status":
            agent = names.get(str(payload["agent_spec_id"]), "an agent")
            what = {
                "live": "switch it LIVE: its events will alert",
                "shadow": "switch it to shadow: events are kept, nothing alerts",
                "paused": "pause it: no box runs it",
                "archived": "archive it: stopped for good, history kept",
            }[payload["status"]]
            return f"Change {agent}: {what}."
        mode = {
            "live": "Runs LIVE: its events alert immediately.",
            "shadow": "Runs in shadow mode: events are recorded but nothing alerts until you switch it live.",
            "paused": "Saved paused: no box runs it yet.",
        }[payload["status"]]
        verb = "Update" if payload.get("agent_spec_id") else "Create"
        summary = names.get("__agent_summary__", "")
        where = f" at {site}" if site else ""
        return f"{verb} task agent{where}. {summary} {mode}"

    raise ValueError(f"no summary template for kind: {kind}")


async def _resolve_camera_names(ctx: ToolContext, camera_ids: set[uuid.UUID]) -> dict[str, str]:
    """Resolve camera display names, scoped to what this user can see.

    Runs at propose time, before any apply-time check — so an id the caller
    cannot see (wrong org, or a site outside their `sites_access`) must not
    resolve to a real name here. `render_summary` already falls back to the
    neutral "a camera" placeholder for any id missing from this dict, so an
    out-of-scope id renders identically to a garbage/nonexistent one — it
    cannot be distinguished from a real, resolvable camera by reading the
    summary.
    """
    if not camera_ids:
        return {}
    q = select(Camera.id, Camera.name).where(
        Camera.id.in_(camera_ids),
        Camera.org_id == ctx.org_id,
        Camera.deleted_at.is_(None),
    )
    q = scope_to_sites(q, Camera.site_id, ctx.user)
    rows = (await ctx.db.execute(q)).all()
    return {str(row[0]): row[1] for row in rows}


def _is_uuid(v: str) -> bool:
    try:
        uuid.UUID(str(v))
        return True
    except ValueError:
        return False


def _ids(kind: str, payload: dict) -> tuple[set, set, set, set]:
    """(camera, site, node, rule) ids a payload mentions."""
    cams: set[uuid.UUID] = set()
    sites: set[uuid.UUID] = set()
    nodes: set[uuid.UUID] = set()
    rules: set[uuid.UUID] = set()
    U = lambda v: uuid.UUID(str(v))  # noqa: E731
    for c in payload.get("cameras") or []:
        cams.add(U(c))
    for c in payload.get("camera_ids") or []:
        cams.add(U(c))
    for key in ("camera_a_id", "camera_b_id", "camera_id"):
        if payload.get(key):
            cams.add(U(payload[key]))
    for link in payload.get("links") or []:
        cams.update({U(link["camera_a_id"]), U(link["camera_b_id"])})
    if payload.get("site_id"):
        sites.add(U(payload["site_id"]))
    if payload.get("node_id"):
        nodes.add(U(payload["node_id"]))
    for n in payload.get("node_ids") or []:
        nodes.add(U(n))
    if payload.get("rule_id"):
        rules.add(U(payload["rule_id"]))
    return cams, sites, nodes, rules


async def _resolve_names(ctx: ToolContext, kind: str, payload: dict) -> dict[str, str]:
    """Display names for every id in the payload, scoped to this user.

    An id the user cannot see resolves to nothing and renders as the neutral
    placeholder, exactly like a garbage id.
    """
    cams, sites, nodes, rules = _ids(kind, payload)
    names = await _resolve_camera_names(ctx, cams)
    if sites:
        q = select(Site.id, Site.name).where(
            Site.id.in_(sites), Site.org_id == ctx.org_id, Site.deleted_at.is_(None)
        )
        q = scope_to_sites(q, Site.id, ctx.user)
        names.update({str(i): n for i, n in (await ctx.db.execute(q)).all()})
    if nodes:
        q = select(Agent.id, Agent.machine_id).where(Agent.id.in_(nodes), Agent.org_id == ctx.org_id)
        q = scope_to_sites(q, Agent.site_id, ctx.user)
        names.update({str(i): f"edge box {m[:12]}" for i, m in (await ctx.db.execute(q)).all()})
    if kind == "agent_spec":
        from app.models.agent_spec import AgentSpecRow
        from app.services import agent_specs

        if payload.get("agent_spec_id"):
            q = select(AgentSpecRow.id, AgentSpecRow.slug).where(
                AgentSpecRow.id == uuid.UUID(str(payload["agent_spec_id"])),
                AgentSpecRow.org_id == ctx.org_id,
            )
            names.update({str(i): f'agent "{n}"' for i, n in (await ctx.db.execute(q)).all()})
        if payload.get("action") == "save":
            plan, issues = agent_specs.compile_spec(payload["spec"])
            if issues:
                raise ValueError("Agent spec is invalid: " + "; ".join(
                    f"{i['path'] or 'spec'}: {i['message']}" for i in issues[:10]))
            src_ids = {uuid.UUID(x) for x in plan["spec"]["sources"] if _is_uuid(x)}
            names.update(await _resolve_camera_names(ctx, src_ids))
            names["__agent_summary__"] = agent_specs.summarise(plan, names)
    if rules:
        q = select(AlertRule.id, AlertRule.name, AlertRule.site_id).where(
            AlertRule.id.in_(rules), AlertRule.org_id == ctx.org_id, AlertRule.deleted_at.is_(None)
        )
        for i, n, _site in (await ctx.db.execute(q)).all():
            names[str(i)] = f'alert rule "{n}"'
    return names


async def create_proposal(
    ctx: ToolContext, kind: str, payload: dict, site_id: uuid.UUID | None
) -> Proposal:
    """Validate `payload`, template a summary, and persist a pending Proposal.

    This is the only thing a write-tool is allowed to do — it never touches
    `alert_rules` or `camera_connections`. Validation failure raises
    `ValueError` with the pydantic message; the tool wrapper turns that into
    an `{"error": ...}` dict the model can read and retry against.
    """
    schema_cls = _SCHEMAS.get(kind)
    if schema_cls is None:
        raise ValueError(f"no proposal schema for kind: {kind}")

    if ctx.proposals_made >= guardrails.MAX_PROPOSALS_PER_TURN:
        raise ValueError("Too many proposals in one turn; ask the user to confirm these first")
    pending = (
        await ctx.db.execute(
            select(func.count()).select_from(Proposal).where(
                Proposal.user_id == ctx.user.id,
                Proposal.status == "pending",
                Proposal.expires_at > datetime.now(timezone.utc),
            )
        )
    ).scalar_one()
    if pending >= guardrails.MAX_PENDING_PER_USER:
        raise ValueError("Too many unconfirmed proposals; apply or dismiss some first")

    try:
        validated = schema_cls.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Invalid proposal parameters") from exc

    # model_dump(mode="json") turns UUIDs into strings so the payload is
    # plain JSON before it goes into the JSONB column.
    clean_payload = validated.model_dump(mode="json")
    if site_id is not None and kind in _NEEDS_SITE | {"node_claim", "node_site"}:
        clean_payload["site_id"] = str(site_id)
    if kind in _NEEDS_SITE and site_id is None:
        raise ValueError("site_id is required")
    if kind == "agent_spec" and clean_payload.get("action") == "save":
        if site_id is None:
            raise ValueError("site_id is required")
        clean_payload["site_id"] = str(site_id)
    if kind == "node_site":
        site_id = validated.site_id

    names = await _resolve_names(ctx, kind, clean_payload)
    summary = render_summary(kind, clean_payload, names)

    prop = Proposal(
        org_id=ctx.org_id,
        site_id=site_id,
        user_id=ctx.user.id,
        conversation_id=ctx.conversation_id,
        kind=kind,
        payload=clean_payload,
        summary=summary,
        status="pending",
        expires_at=datetime.now(timezone.utc) + PROPOSAL_TTL,
        risk=proposal_risk(kind, clean_payload),
        payload_digest=guardrails.payload_digest(kind, clean_payload),
    )
    ctx.db.add(prop)
    await ctx.db.flush()
    ctx.proposals_made += 1
    return prop


async def _load_proposal_for_user(db, user, proposal_id: uuid.UUID) -> Proposal:
    prop = (
        await db.execute(
            select(Proposal).where(
                Proposal.id == proposal_id,
                Proposal.org_id == user.org_id,
                Proposal.user_id == user.id,
            ).with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if prop is None or prop.org_id != user.org_id:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return prop


async def _apply_alert_rule(db, user, prop: Proposal) -> uuid.UUID:
    try:
        body = AssistantAlert.model_validate(prop.payload)
    except ValidationError:
        raise HTTPException(status_code=409, detail="Please recreate this alert proposal")
    # Older cards didn't disclose recipients. Require fresh confirmation.
    if not prop.summary.endswith(_recipient_summary(body.notify_contacts)):
        raise HTTPException(status_code=409, detail="Please recreate this alert proposal")
    rule = await create_authorized_rule(db, user, body)
    return rule.id


async def _proposal_site(db, user, prop: Proposal) -> Site:
    if prop.site_id is None:
        raise HTTPException(status_code=409, detail="Proposal is missing a site")
    # Mirrors backend/app/api/camera_connections.py:_load_site exactly (org
    # filter + scope_to_sites): a site-restricted admin must not be able to
    # apply a proposal for a site outside their sites_access.
    site_q = select(Site).where(Site.id == prop.site_id, Site.deleted_at.is_(None))
    if user.role != "super_admin":
        site_q = site_q.where(Site.org_id == user.org_id)
    site_q = scope_to_sites(site_q, Site.id, user)
    site = (await db.execute(site_q)).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Site not found")
    return site


async def _connect(db, site: Site, a: uuid.UUID, b: uuid.UUID, label: str | None) -> uuid.UUID:
    if a == b:
        raise HTTPException(status_code=400, detail="A camera cannot connect to itself")
    cameras = (
        await db.execute(
            select(Camera).where(
                Camera.id.in_([a, b]),
                Camera.org_id == site.org_id,
                Camera.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    if len(cameras) != 2:
        raise HTTPException(status_code=404, detail="Camera not found")
    if any(c.site_id != site.id for c in cameras):
        raise HTTPException(status_code=400, detail="Both cameras must belong to this site")

    a_id, b_id = normalise_pair(a, b)
    existing = (
        await db.execute(
            select(CameraConnection).where(
                CameraConnection.camera_a_id == a_id,
                CameraConnection.camera_b_id == b_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Same idempotency as the route: drawing an edge that already exists
        # returns it rather than erroring.
        return existing.id

    conn = CameraConnection(
        org_id=site.org_id, site_id=site.id, camera_a_id=a_id, camera_b_id=b_id, label=label,
    )
    db.add(conn)
    await db.flush()
    return conn.id


async def _apply_camera_connection(db, user, prop: Proposal) -> uuid.UUID:
    body = CreateConnectionRequest.model_validate(prop.payload)
    site = await _proposal_site(db, user, prop)
    return await _connect(db, site, body.camera_a_id, body.camera_b_id, body.label)


async def _apply_camera_map(db, user, prop: Proposal) -> uuid.UUID | None:
    body = CameraMapProposal.model_validate(prop.payload)
    site = await _proposal_site(db, user, prop)
    first = None
    for link in body.links:
        cid = await _connect(db, site, link.camera_a_id, link.camera_b_id, link.label)
        first = first or cid
    return first


async def _apply_webhook_connection(db, user, prop: Proposal) -> uuid.UUID:
    body = WebhookConnection.model_validate(prop.payload)
    rule = await create_authorized_rule(db, user, body.as_alert())
    return rule.id


async def _apply_rule_change(db, user, prop: Proposal) -> uuid.UUID:
    from app.api.alerts import update_rule
    from app.schemas.alert import UpdateAlertRuleRequest

    body = RuleChange.model_validate(prop.payload)
    changes = {k: v for k, v in (("mode", body.mode), ("enabled", body.enabled)) if v is not None}
    await update_rule(body.rule_id, UpdateAlertRuleRequest(**changes), db=db, user=user)
    return body.rule_id


CLAIMS_PER_HOUR = 10


async def _apply_node_claim(db, user, prop: Proposal) -> uuid.UUID | None:
    from app.config import settings
    from app.core.redis import get_redis
    from app.services.device_provision_service import DeviceProvisionService

    body = NodeClaim.model_validate(prop.payload)
    if user.org_id is None:
        raise HTTPException(status_code=400, detail="user has no org assigned")
    site = await _proposal_site(db, user, prop) if prop.site_id else None

    # The HTTP claim route is IP rate-limited; this path is not behind it,
    # so it carries its own per-user budget against code guessing.
    r = await get_redis()
    key = f"assistant:claims:{user.id}"
    count = await r.incrby(key, len(body.codes))
    if count == len(body.codes):
        await r.expire(key, 3600)
    if count > CLAIMS_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many box claims this hour")

    svc = DeviceProvisionService(db)
    first = None
    failed = []
    for code in body.codes:
        try:
            prov = await svc.claim(code, user.org_id, settings.relay_public_url)
        except ValueError:
            failed.append(f"NW-{code}")
            continue
        first = first or prov.agent_id
        if site is not None and prov.agent_id is not None:
            agent = (await db.execute(select(Agent).where(Agent.id == prov.agent_id))).scalar_one()
            agent.site_id = site.id
    await db.flush()
    if failed and first is None:
        raise HTTPException(status_code=400, detail=f"Invalid or expired code: {', '.join(failed)}")
    if failed:
        prop.summary = prop.summary + f" Not linked (invalid or expired): {', '.join(failed)}."
    return first


async def _apply_node_site(db, user, prop: Proposal) -> uuid.UUID:
    from app.services.agent_scope import visible_agent
    from app.services.camera_placement import bump_assignment_version, reconcile_site

    body = NodeSite.model_validate(prop.payload)
    site = await _proposal_site(db, user, prop)
    agent = await visible_agent(body.node_id, user, db)
    if agent.org_id != site.org_id:
        raise HTTPException(status_code=404, detail="agent not found")
    elsewhere = (
        await db.execute(
            select(func.count()).select_from(Camera).where(
                Camera.agent_id == agent.id, Camera.site_id != site.id, Camera.deleted_at.is_(None)
            )
        )
    ).scalar_one()
    if elsewhere:
        raise HTTPException(
            status_code=409,
            detail="This box is analysing cameras at another site; unpin or move them first",
        )
    old_site = agent.site_id
    agent.site_id = site.id
    await db.flush()
    await bump_assignment_version(db, agent.id)
    if old_site and old_site != site.id:
        await reconcile_site(db, agent.org_id, old_site)
    await reconcile_site(db, agent.org_id, site.id)
    return agent.id


async def _apply_node_scan(db, user, prop: Proposal) -> uuid.UUID:
    from app.api.agents import trigger_scan

    body = NodeScan.model_validate(prop.payload)
    offline = []
    for node_id in body.node_ids:
        try:
            await trigger_scan(node_id, user=user, db=db)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            offline.append(node_id)
    if len(offline) == len(body.node_ids):
        raise HTTPException(status_code=409, detail="None of these boxes is connected right now")
    return body.node_ids[0]


async def _apply_node_pin(db, user, prop: Proposal) -> uuid.UUID:
    from app.api.fleet import pin_camera
    from app.schemas.fleet import PinCameraRequest

    body = NodePin.model_validate(prop.payload)
    await pin_camera(body.camera_id, PinCameraRequest(agent_id=body.node_id), db=db, user=user)
    return body.camera_id


async def _apply_setup_run(db, user, prop: Proposal) -> uuid.UUID:
    from app.api.camera_setup import start_setup_run
    from app.schemas.camera_setup import StartRunRequest

    body = SetupRunProposal.model_validate(prop.payload)
    if prop.site_id is None:
        raise HTTPException(status_code=409, detail="Proposal is missing a site")
    run = await start_setup_run(
        prop.site_id, StartRunRequest(camera_ids=body.camera_ids), db=db, user=user
    )
    return run.id


async def _apply_agent_spec(db, user, prop: Proposal) -> uuid.UUID:
    from app.services import agent_specs

    body = AgentSpecProposal.model_validate(prop.payload)
    if body.action == "status":
        row = await agent_specs.set_status(db, user, body.agent_spec_id, body.status)
        return row.id
    if prop.site_id is None:
        raise HTTPException(status_code=409, detail="Proposal is missing a site")
    row = await agent_specs.save(
        db, user, site_id=prop.site_id, spec=body.spec, status=body.status,
        node_id=body.node_id, agent_spec_id=body.agent_spec_id,
    )
    return row.id


_APPLIERS = {
    "alert_rule": _apply_alert_rule,
    "camera_connection": _apply_camera_connection,
    "camera_map": _apply_camera_map,
    "webhook_connection": _apply_webhook_connection,
    "rule_change": _apply_rule_change,
    "node_claim": _apply_node_claim,
    "node_site": _apply_node_site,
    "node_scan": _apply_node_scan,
    "node_pin": _apply_node_pin,
    "setup_run": _apply_setup_run,
    "agent_spec": _apply_agent_spec,
}


async def apply_proposal(db, user, proposal_id: uuid.UUID) -> dict:
    """Execute a pending proposal.

    Scope is re-checked against the CURRENT session user, not against
    whoever created the proposal: a proposal is a request, not a capability,
    and permissions can change between proposing and applying.
    """
    prop = await _load_proposal_for_user(db, user, proposal_id)

    # Idempotent: a double-click must not create two alert rules.
    if prop.status == "applied":
        return {"status": "applied", "already": True}
    if prop.status != "pending":
        raise HTTPException(status_code=409, detail=f"Proposal is {prop.status}")
    if prop.expires_at <= datetime.now(timezone.utc):
        prop.status = "expired"
        await db.flush()
        raise HTTPException(status_code=409, detail="Proposal has expired")

    # Both underlying create paths require admin; enforce it here rather than
    # letting the service call fail deeper with a confusing error.
    require_role(user, "admin")

    applier = _APPLIERS.get(prop.kind)
    if applier is None:
        raise HTTPException(status_code=500, detail=f"unknown proposal kind: {prop.kind}")

    # The card the user read must be the change that runs. Rows created
    # before digests existed carry none and are checked as before.
    if prop.payload_digest is not None and (
        guardrails.payload_digest(prop.kind, prop.payload) != prop.payload_digest
    ):
        raise HTTPException(status_code=409, detail="This proposal changed after it was shown; ask again")

    created_id = await applier(db, user, prop)

    prop.status = "applied"
    prop.applied_at = datetime.now(timezone.utc)
    prop.result_id = created_id
    await db.flush()
    return {"status": "applied", "id": str(created_id) if created_id else None}


async def reject_proposal(db, user, proposal_id: uuid.UUID) -> None:
    """Reject a pending proposal.

    Rejected and expired rows are retained: a declined suggestion is signal
    about where the assistant is wrong.
    """
    prop = await _load_proposal_for_user(db, user, proposal_id)
    if prop.status != "pending":
        raise HTTPException(status_code=409, detail=f"Proposal is {prop.status}")
    prop.status = "rejected"
    await db.flush()
