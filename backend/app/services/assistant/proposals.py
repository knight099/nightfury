"""Proposal service: the assistant's entire write path.

Nothing in this module writes to `alert_rules` or `camera_connections`. A
proposal is a row in `assistant_proposals` (Task 1) describing a change the
assistant wants to make; only a human applying it — via `apply_proposal`,
called from an authenticated API route, never from a tool — turns that into
a real row. See `backend/app/services/assistant/tools/propose.py` for the
tool-facing side of this, which only ever calls `create_proposal`.
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pydantic import ValidationError, model_validator
from sqlalchemy import select

from app.core.dependencies import require_role, scope_to_sites
from app.core.egress import check_url_syntax
from app.models.camera import Camera
from app.models.camera_connection import CameraConnection
from app.services.alert_policy import create_authorized_rule
from app.models.proposal import Proposal
from app.models.site import Site
from app.schemas.alert import CreateAlertRuleRequest
from app.schemas.journey import CreateConnectionRequest
from app.services.assistant.registry import ToolContext
from app.services.journeys import normalise_pair

PROPOSAL_TTL = timedelta(hours=24)


class AssistantAlert(CreateAlertRuleRequest):
    """Limit the assistant to the channels and fields offered by its tool."""

    @model_validator(mode="after")
    def check_delivery(self):
        channels = set(self.notify_channels)
        if not channels or not channels <= {"email", "whatsapp", "webhook"}:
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


_SCHEMAS = {
    "alert_rule": AssistantAlert,
    "camera_connection": CreateConnectionRequest,
}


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
        return (
            f"Create alert rule \"{payload['name']}\": notify via {channels} "
            f"on {sev}-or-higher events at {where}{when}. {recipients}"
        )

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

    try:
        validated = schema_cls.model_validate(payload)
    except ValidationError as exc:
        raise ValueError("Invalid proposal parameters") from exc

    # model_dump(mode="json") turns UUIDs into strings so the payload is
    # plain JSON before it goes into the JSONB column.
    clean_payload = validated.model_dump(mode="json")

    camera_ids: set[uuid.UUID] = set()
    if kind == "alert_rule":
        camera_ids.update(validated.cameras)
    else:  # camera_connection
        camera_ids.add(validated.camera_a_id)
        camera_ids.add(validated.camera_b_id)

    names = await _resolve_camera_names(ctx, camera_ids)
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
    )
    ctx.db.add(prop)
    await ctx.db.flush()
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


async def _apply_camera_connection(db, user, prop: Proposal) -> uuid.UUID:
    body = CreateConnectionRequest.model_validate(prop.payload)
    if prop.site_id is None:
        raise HTTPException(status_code=409, detail="Proposal is missing a site")

    # Mirrors backend/app/api/camera_connections.py:_load_site exactly (org
    # filter + scope_to_sites), not a hand-rolled variant — a site-restricted
    # admin must not be able to apply a connection proposal for a site
    # outside their sites_access, the same as the route enforces.
    site_q = select(Site).where(Site.id == prop.site_id, Site.deleted_at.is_(None))
    if user.role != "super_admin":
        site_q = site_q.where(Site.org_id == user.org_id)
    site_q = scope_to_sites(site_q, Site.id, user)
    site = (await db.execute(site_q)).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Site not found")

    if body.camera_a_id == body.camera_b_id:
        raise HTTPException(status_code=400, detail="A camera cannot connect to itself")

    cameras = (
        (
            await db.execute(
                select(Camera).where(
                    Camera.id.in_([body.camera_a_id, body.camera_b_id]),
                    Camera.org_id == site.org_id,
                    Camera.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if len(cameras) != 2:
        raise HTTPException(status_code=404, detail="Camera not found")
    if any(c.site_id != site.id for c in cameras):
        raise HTTPException(status_code=400, detail="Both cameras must belong to this site")

    a_id, b_id = normalise_pair(body.camera_a_id, body.camera_b_id)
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
        org_id=site.org_id,
        site_id=site.id,
        camera_a_id=a_id,
        camera_b_id=b_id,
        label=body.label,
    )
    db.add(conn)
    await db.flush()
    return conn.id


_APPLIERS = {
    "alert_rule": _apply_alert_rule,
    "camera_connection": _apply_camera_connection,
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

    created_id = await applier(db, user, prop)

    prop.status = "applied"
    prop.applied_at = datetime.now(timezone.utc)
    await db.flush()
    return {"status": "applied", "id": str(created_id)}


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
