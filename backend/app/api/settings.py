"""Org settings routes — owners manage their own org and team."""
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role
from app.core.security import hash_password
from app.core.sessions import session_manager
from app.models.ai_usage import AIUsage
from app.models.camera import Camera
from app.models.edge_ai_usage import EdgeAIUsage
from app.models.organization import Organization
from app.models.user import User
from app.services.vision_pricing import vision_cost
from app.schemas.auth import UserResponse
from app.schemas.organization import OrgResponse, UpdateOrgRequest
from app.schemas.whatsapp_alerts import (
    CreateWhatsAppAlertContactRequest,
    UpdateWhatsAppAlertContactRequest,
    WhatsAppAlertContact,
)
from app.services.retention import (
    MAX_RETENTION_DAYS,
    MIN_RETENTION_DAYS,
    SETTINGS_KEY as RETENTION_SETTINGS_KEY,
    retention_days_for,
)
from app.services.soft_delete_service import soft_delete_service
from app.services.whatsapp_alert_service import whatsapp_alert_service

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("/org", response_model=OrgResponse)
async def get_my_org(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Get current user's organization details."""
    if not user.org_id:
        raise HTTPException(status_code=400, detail="No organization associated")
    result = await db.execute(
        select(Organization).where(Organization.id == user.org_id, Organization.deleted_at.is_(None))
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return OrgResponse.model_validate(org)


@router.patch("/org", response_model=OrgResponse)
async def update_my_org(
    body: UpdateOrgRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Update own organization (owner only)."""
    require_role(user, "owner")
    if not user.org_id:
        raise HTTPException(status_code=400, detail="No organization associated")

    result = await db.execute(
        select(Organization).where(Organization.id == user.org_id, Organization.deleted_at.is_(None))
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(org, field, value)
    await db.flush()
    return OrgResponse.model_validate(org)


@router.get("/team", response_model=list[UserResponse])
async def list_team(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """List users in own organization. Viewers only see other viewers."""
    if not user.org_id:
        raise HTTPException(status_code=400, detail="No organization associated")

    q = select(User).where(User.org_id == user.org_id, User.deleted_at.is_(None))
    if user.role == "viewer":
        q = q.where(User.role == "viewer")
    result = await db.execute(q.order_by(User.created_at.desc()))
    return [UserResponse.model_validate(u) for u in result.scalars().all()]


@router.patch("/team/{user_id}", response_model=UserResponse)
async def update_team_member(
    user_id: uuid.UUID,
    body: dict,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Update a team member's role or active status (owner only)."""
    require_role(user, "owner")

    result = await db.execute(
        select(User).where(User.id == user_id, User.org_id == user.org_id, User.deleted_at.is_(None))
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your org")

    if target.id == user.id:
        raise HTTPException(status_code=400, detail="Cannot modify yourself here")

    allowed_fields = {"name", "role", "is_active"}
    for field, value in body.items():
        if field in allowed_fields:
            if field == "role" and value not in ("admin", "operator", "viewer"):
                raise HTTPException(status_code=400, detail="Can only assign admin, operator, or viewer roles")
            setattr(target, field, value)
    await db.flush()
    return UserResponse.model_validate(target)


@router.delete("/team/{user_id}", status_code=204)
async def remove_team_member(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Remove a user from own organization (owner only)."""
    require_role(user, "owner")

    result = await db.execute(
        select(User).where(User.id == user_id, User.org_id == user.org_id, User.deleted_at.is_(None))
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your org")

    if target.id == user.id:
        raise HTTPException(status_code=400, detail="Cannot remove yourself")

    if target.role == "owner":
        raise HTTPException(status_code=400, detail="Cannot remove another owner")

    await session_manager.revoke_all_user_sessions(str(target.id))
    await soft_delete_service.delete_user(target, db)


@router.post("/team/{user_id}/reset-password", status_code=200)
async def reset_team_member_password(
    user_id: uuid.UUID,
    body: dict,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Reset a team member's password (owner only). Sets must_change_password."""
    require_role(user, "owner")

    new_password = body.get("new_password", "")
    if len(new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")

    result = await db.execute(
        select(User).where(User.id == user_id, User.org_id == user.org_id, User.deleted_at.is_(None))
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your org")

    target.password_hash = hash_password(new_password)
    target.must_change_password = True
    await db.flush()
    await session_manager.revoke_all_user_sessions(str(target.id))
    return {"status": "ok", "message": f"Password reset for {target.username}"}


# ── AI Usage Reporting (owner) ──────────────────────────────────────────────


@router.get("/ai-usage")
async def org_ai_usage(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(100, ge=1, le=500),
):
    """Org-wide AI usage report — owner only. Returns aggregate, per-user breakdown, recent calls."""
    require_role(user, "owner")
    if not user.org_id:
        raise HTTPException(status_code=400, detail="No organization associated")

    since = datetime.now(timezone.utc) - timedelta(days=days)

    # Aggregate
    agg_q = select(
        func.count(AIUsage.id).label("calls"),
        func.coalesce(func.sum(AIUsage.prompt_tokens), 0).label("prompt_tokens"),
        func.coalesce(func.sum(AIUsage.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(AIUsage.total_tokens), 0).label("total_tokens"),
        func.coalesce(func.sum(AIUsage.cost_usd), 0.0).label("cost_usd"),
        func.coalesce(func.avg(AIUsage.latency_ms), 0).label("avg_latency_ms"),
    ).where(AIUsage.org_id == user.org_id, AIUsage.timestamp >= since)
    agg_row = (await db.execute(agg_q)).one()

    # Per-user breakdown
    per_user_q = (
        select(
            AIUsage.user_id,
            func.count(AIUsage.id).label("calls"),
            func.coalesce(func.sum(AIUsage.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(AIUsage.cost_usd), 0.0).label("cost_usd"),
        )
        .where(AIUsage.org_id == user.org_id, AIUsage.timestamp >= since)
        .group_by(AIUsage.user_id)
        .order_by(desc("cost_usd"))
    )
    per_user_rows = (await db.execute(per_user_q)).all()

    # Resolve usernames
    user_ids = [r.user_id for r in per_user_rows]
    user_map = {}
    if user_ids:
        u_rows = (await db.execute(select(User.id, User.username, User.name).where(User.id.in_(user_ids)))).all()
        user_map = {u.id: {"username": u.username, "name": u.name} for u in u_rows}

    per_user = [
        {
            "user_id": str(r.user_id),
            "username": user_map.get(r.user_id, {}).get("username", "?"),
            "name": user_map.get(r.user_id, {}).get("name", "?"),
            "calls": r.calls,
            "total_tokens": int(r.total_tokens),
            "cost_usd": float(r.cost_usd),
        }
        for r in per_user_rows
    ]

    # Recent calls
    recent_q = (
        select(AIUsage, User.username)
        .join(User, User.id == AIUsage.user_id)
        .where(AIUsage.org_id == user.org_id, AIUsage.timestamp >= since)
        .order_by(desc(AIUsage.timestamp))
        .limit(limit)
    )
    recent_rows = (await db.execute(recent_q)).all()
    recent = [
        {
            "id": str(row.AIUsage.id),
            "timestamp": row.AIUsage.timestamp.isoformat(),
            "username": row.username,
            "model": row.AIUsage.model,
            "operation": row.AIUsage.operation,
            "prompt_tokens": row.AIUsage.prompt_tokens,
            "output_tokens": row.AIUsage.output_tokens,
            "total_tokens": row.AIUsage.total_tokens,
            "latency_ms": row.AIUsage.latency_ms,
            "cost_usd": row.AIUsage.cost_usd,
        }
        for row in recent_rows
    ]

    return {
        "period_days": days,
        "aggregate": {
            "calls": agg_row.calls or 0,
            "prompt_tokens": int(agg_row.prompt_tokens or 0),
            "output_tokens": int(agg_row.output_tokens or 0),
            "total_tokens": int(agg_row.total_tokens or 0),
            "cost_usd": float(agg_row.cost_usd or 0.0),
            "avg_latency_ms": int(agg_row.avg_latency_ms or 0),
        },
        "by_user": per_user,
        "recent": recent,
        "edge": await _edge_usage(db, user.org_id, since),
    }


async def _edge_usage(db: AsyncSession, org_id, since) -> dict:
    """Vision usage measured on edge boxes (provider-reported tokens), per camera.

    Priced from the tokens at read time with the current price table, so a
    corrected price re-prices history; models without a price are listed in
    ``unpriced_models`` and left out of ``cost_usd`` rather than counted as $0.
    """
    rows = (
        await db.execute(
            select(
                EdgeAIUsage.camera_id,
                Camera.name,
                EdgeAIUsage.provider,
                EdgeAIUsage.model,
                func.coalesce(func.sum(EdgeAIUsage.calls), 0).label("calls"),
                func.coalesce(func.sum(EdgeAIUsage.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(EdgeAIUsage.output_tokens), 0).label("output_tokens"),
            )
            .join(Camera, Camera.id == EdgeAIUsage.camera_id)
            .where(EdgeAIUsage.org_id == org_id, EdgeAIUsage.bucket_at >= since)
            .group_by(EdgeAIUsage.camera_id, Camera.name, EdgeAIUsage.provider, EdgeAIUsage.model)
        )
    ).all()
    unpriced: set[str] = set()
    cams: dict[tuple, dict] = {}
    for r in rows:
        key = (r.camera_id, r.provider)
        c = cams.setdefault(key, {
            "camera_id": str(r.camera_id), "camera_name": r.name, "provider": r.provider,
            "calls": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
        })
        c["calls"] += int(r.calls)
        c["input_tokens"] += int(r.input_tokens)
        c["output_tokens"] += int(r.output_tokens)
        cost = vision_cost(r.model, int(r.input_tokens), int(r.output_tokens))
        if cost is None:
            unpriced.add(r.model)
        else:
            c["cost_usd"] += cost
    by_camera = sorted(cams.values(), key=lambda c: c["cost_usd"], reverse=True)
    for c in by_camera:
        c["cost_usd"] = round(c["cost_usd"], 6)
    return {
        "calls": sum(r["calls"] for r in by_camera),
        "input_tokens": sum(r["input_tokens"] for r in by_camera),
        "output_tokens": sum(r["output_tokens"] for r in by_camera),
        "cost_usd": round(sum(r["cost_usd"] for r in by_camera), 6),
        "unpriced_models": sorted(unpriced),
        "by_camera": by_camera,
    }


# ── WhatsApp Instant Alerts (owner) ──────────────────────────────────────────


async def _get_org_or_404(db: AsyncSession, user: User) -> Organization:
    if not user.org_id:
        raise HTTPException(status_code=400, detail="No organization associated")
    result = await db.execute(
        select(Organization).where(Organization.id == user.org_id, Organization.deleted_at.is_(None))
    )
    org = result.scalar_one_or_none()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return org


@router.get("/whatsapp-alerts", response_model=list[WhatsAppAlertContact])
async def list_whatsapp_alert_contacts(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    org = await _get_org_or_404(db, user)
    return org.whatsapp_alert_contacts


@router.post("/whatsapp-alerts", response_model=list[WhatsAppAlertContact], status_code=201)
async def add_whatsapp_alert_contact(
    body: CreateWhatsAppAlertContactRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    require_role(user, "owner")
    org = await _get_org_or_404(db, user)
    try:
        return await whatsapp_alert_service.add_contact(org, body.number, db)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/whatsapp-alerts/{contact_id}", response_model=list[WhatsAppAlertContact])
async def update_whatsapp_alert_contact(
    contact_id: str,
    body: UpdateWhatsAppAlertContactRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    require_role(user, "owner")
    org = await _get_org_or_404(db, user)
    try:
        return await whatsapp_alert_service.update_contact(
            org, contact_id, db, number=body.number, enabled=body.enabled
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/whatsapp-alerts/{contact_id}", response_model=list[WhatsAppAlertContact])
async def delete_whatsapp_alert_contact(
    contact_id: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    require_role(user, "owner")
    org = await _get_org_or_404(db, user)
    try:
        return await whatsapp_alert_service.delete_contact(org, contact_id, db)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))


class RetentionRequest(BaseModel):
    """Days to keep events and their media. None/0 = keep forever."""

    retention_days: int | None = None


@router.get("/org/retention")
async def get_retention(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    org = await _get_org_or_404(db, user)
    return {
        "retention_days": retention_days_for(org),
        "min_days": MIN_RETENTION_DAYS,
        "max_days": MAX_RETENTION_DAYS,
    }


@router.put("/org/retention")
async def set_retention(
    body: RetentionRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Set the event retention window.

    A dedicated, validated endpoint rather than writing raw JSONB through
    PATCH /org: this value causes irreversible deletion of a customer's
    evidence, so an out-of-range typo must be rejected at the edge instead of
    landing in settings and being discovered by the nightly purge.

    It also merges into `settings` rather than replacing it, so setting
    retention cannot clobber unrelated keys.
    """
    require_role(user, "owner")
    org = await _get_org_or_404(db, user)

    days = body.retention_days
    if days is not None and days > 0 and not (MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS):
        raise HTTPException(
            status_code=400,
            detail=(
                f"retention_days must be between {MIN_RETENTION_DAYS} and "
                f"{MAX_RETENTION_DAYS}, or omitted to keep events forever"
            ),
        )

    updated = dict(org.settings or {})
    if days is None or days <= 0:
        updated.pop(RETENTION_SETTINGS_KEY, None)
    else:
        updated[RETENTION_SETTINGS_KEY] = days
    # Reassign rather than mutate: SQLAlchemy does not track in-place changes
    # to a JSONB dict, so mutating org.settings would not be persisted.
    org.settings = updated
    await db.flush()

    return {"retention_days": retention_days_for(org)}


class ReidRequest(BaseModel):
    enabled: bool


@router.get("/org/reid")
async def get_reid(
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    from app.services import reid

    org = await _get_org_or_404(db, user)
    return {"enabled": reid.reid_enabled(org), "caveat": reid.CAVEAT}


@router.put("/org/reid")
async def set_reid(
    body: ReidRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    """Turn cross-camera re-identification on or off for the org.

    On: every edge box of the org starts describing people in event frames
    (its next assignments poll). Off: boxes stop, and every stored appearance
    vector of the org is deleted at once rather than left to age out.
    """
    from sqlalchemy import delete, update

    from app.models.agent import Agent
    from app.models.person_sighting import PersonSighting
    from app.services import reid

    require_role(user, "owner")
    org = await _get_org_or_404(db, user)
    updated = dict(org.settings or {})
    if body.enabled:
        updated[reid.SETTINGS_KEY] = True
    else:
        updated.pop(reid.SETTINGS_KEY, None)
        await db.execute(delete(PersonSighting).where(PersonSighting.org_id == org.id))
    org.settings = updated
    # Boxes learn the change from their assignments, which are cached by ETag.
    await db.execute(
        update(Agent).where(Agent.org_id == org.id)
        .values(assignment_version=Agent.assignment_version + 1)
    )
    await db.flush()
    return {"enabled": reid.reid_enabled(org), "caveat": reid.CAVEAT}
