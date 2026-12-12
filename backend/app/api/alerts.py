import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    permitted_site_ids,
    require_role,
    scope_to_sites,
)
from app.core.egress import UnsafeURLError, check_url_syntax
from app.core.redis import get_redis
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.models.site import Site
from app.models.user import User
from app.schemas.alert import (
    AlertHistoryResponse,
    AlertRuleResponse,
    CreateAlertRuleRequest,
    TestNotificationResponse,
    UpdateAlertRuleRequest,
)
from app.services.notification_service import notification_service
from app.services.soft_delete_service import soft_delete_service

router = APIRouter(prefix="/api/alerts", tags=["alerts"])

TEST_NOTIFICATION_LIMIT = 5
TEST_NOTIFICATION_WINDOW_SECONDS = 3600


def _rule_query(user: User, include_deleted: bool = False):
    q = select(AlertRule)
    if not include_deleted:
        q = q.where(AlertRule.deleted_at.is_(None))
    if user.role != "super_admin":
        q = q.where(AlertRule.org_id == user.org_id)
    # Site-restricted users see only rules pinned to one of their sites.
    # Org-wide rules (site_id NULL) can name cameras anywhere in the org,
    # so they stay invisible to them — same policy as org-wide digests.
    return scope_to_sites(q, AlertRule.site_id, user)


def _validate_webhook_url(url: str | None) -> None:
    if not url:
        return
    try:
        check_url_syntax(url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _validate_rule_targets(
    db: AsyncSession,
    user: User,
    org_id: uuid.UUID,
    site_id: uuid.UUID | None,
    cameras: list[uuid.UUID] | None,
) -> None:
    """Reject a rule that points at sites or cameras outside the caller's reach."""
    site_ids = permitted_site_ids(user)
    if site_ids is not None and site_id is None:
        raise HTTPException(
            status_code=403, detail="Site-restricted users must set site_id"
        )
    if site_id is not None:
        q = select(Site.id).where(Site.id == site_id, Site.org_id == org_id)
        q = scope_to_sites(q, Site.id, user)
        if (await db.execute(q)).scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Site not found")
    if cameras:
        q = select(Camera.id).where(
            Camera.id.in_(cameras),
            Camera.org_id == org_id,
            Camera.deleted_at.is_(None),
        )
        if site_id is not None:
            q = q.where(Camera.site_id == site_id)
        q = scope_to_sites(q, Camera.site_id, user)
        found = set((await db.execute(q)).scalars().all())
        if found != set(cameras):
            raise HTTPException(status_code=404, detail="Camera not found")


@router.get("/rules", response_model=list[AlertRuleResponse])
async def list_rules(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    org_id: uuid.UUID | None = Query(None),
    include_deleted: bool = Query(False),
):
    q = _rule_query(user, include_deleted=include_deleted)
    if user.role == "super_admin" and org_id:
        q = q.where(AlertRule.org_id == org_id)
    result = await db.execute(q.order_by(AlertRule.created_at.desc()))
    rules = result.scalars().all()
    counts = await _shadow_counts(db, [r.id for r in rules if r.mode == "shadow"])
    out = []
    for r in rules:
        resp = AlertRuleResponse.model_validate(r)
        if r.mode == "shadow":
            resp.shadow_matches_7d = counts.get(r.id, 0)
        out.append(resp)
    return out


async def _shadow_counts(db: AsyncSession, rule_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Distinct events each shadow rule matched in the last 7 days."""
    if not rule_ids:
        return {}
    since = datetime.now(timezone.utc) - timedelta(days=7)
    rows = await db.execute(
        select(AlertHistory.rule_id, func.count(func.distinct(AlertHistory.event_id)))
        .where(
            AlertHistory.rule_id.in_(rule_ids),
            AlertHistory.status == "shadow",
            AlertHistory.sent_at >= since,
        )
        .group_by(AlertHistory.rule_id)
    )
    return {rid: n for rid, n in rows.all()}


@router.post("/rules", response_model=AlertRuleResponse, status_code=201)
async def create_rule(
    body: CreateAlertRuleRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_role(user, "admin")
    await _validate_rule_targets(db, user, user.org_id, body.site_id, body.cameras)
    _validate_webhook_url(body.webhook_url)

    rule = AlertRule(
        org_id=user.org_id,
        name=body.name,
        site_id=body.site_id,
        cameras=body.cameras,
        event_types=body.event_types,
        min_severity=body.min_severity,
        time_window=body.time_window,
        zones=body.zones,
        notify_channels=body.notify_channels,
        notify_contacts=body.notify_contacts,
        webhook_url=body.webhook_url,
        cooldown_seconds=body.cooldown_seconds,
        escalation=body.escalation,
        mode=body.mode,
    )
    db.add(rule)
    await db.flush()
    return AlertRuleResponse.model_validate(rule)


@router.patch("/rules/{rule_id}", response_model=AlertRuleResponse)
async def update_rule(
    rule_id: uuid.UUID,
    body: UpdateAlertRuleRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_role(user, "admin")

    q = _rule_query(user).where(AlertRule.id == rule_id)
    result = await db.execute(q)
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")

    changes = body.model_dump(exclude_unset=True)
    _validate_webhook_url(changes.get("webhook_url"))
    if "site_id" in changes or "cameras" in changes:
        await _validate_rule_targets(
            db,
            user,
            rule.org_id,
            changes.get("site_id", rule.site_id),
            changes.get("cameras", rule.cameras),
        )

    for field, value in changes.items():
        setattr(rule, field, value)
    await db.flush()
    return AlertRuleResponse.model_validate(rule)


@router.delete("/rules/{rule_id}", status_code=204)
async def delete_rule(
    rule_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_role(user, "admin")

    q = _rule_query(user).where(AlertRule.id == rule_id)
    result = await db.execute(q)
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    await soft_delete_service.delete_alert_rule(rule, db)


@router.post("/rules/{rule_id}/restore", response_model=AlertRuleResponse)
async def restore_rule(
    rule_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    require_role(user, "admin")

    q = _rule_query(user, include_deleted=True).where(AlertRule.id == rule_id)
    result = await db.execute(q)
    rule = result.scalar_one_or_none()
    if not rule:
        raise HTTPException(status_code=404, detail="Rule not found")
    if rule.deleted_at is None:
        raise HTTPException(status_code=400, detail="Rule is not deleted")
    await soft_delete_service.restore_alert_rule(rule, db)
    return AlertRuleResponse.model_validate(rule)


@router.get("/history", response_model=list[AlertHistoryResponse])
async def alert_history(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
    rule_id: uuid.UUID | None = Query(None),
    include_shadow: bool = Query(False),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=100),
):
    q = select(AlertHistory)
    if not include_shadow:
        q = q.where(AlertHistory.status != "shadow")
    if user.role != "super_admin":
        q = q.where(AlertHistory.org_id == user.org_id)
    if permitted_site_ids(user) is not None:
        q = scope_to_sites(
            q.join(Event, Event.id == AlertHistory.event_id), Event.site_id, user
        )
    if rule_id:
        q = q.where(AlertHistory.rule_id == rule_id)

    q = q.order_by(AlertHistory.sent_at.desc()).offset((page - 1) * per_page).limit(per_page)
    result = await db.execute(q)
    return [AlertHistoryResponse.model_validate(h) for h in result.scalars().all()]


@router.post("/test", response_model=TestNotificationResponse)
async def send_test_notification(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TestNotificationResponse:
    """Prove the delivery channel works, without touching Gemini or an Event row.

    Onboarding's final step needs a real signal that WhatsApp/email actually
    reaches the customer before asking them to trust a walk-test. Sends
    through the same contacts an alert rule would notify, but the message is
    explicitly labelled as a test so it can never be mistaken for a real
    detection.
    """
    redis = await get_redis()
    rl_key = f"onboarding:test_notify:{user.org_id}"
    count = await redis.incr(rl_key)
    if count == 1:
        await redis.expire(rl_key, TEST_NOTIFICATION_WINDOW_SECONDS)
    if count > TEST_NOTIFICATION_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Too many test notifications sent. Try again in a bit.",
        )

    q = _rule_query(user).where(AlertRule.enabled.is_(True))
    if user.role == "super_admin":
        q = q.where(AlertRule.org_id == user.org_id)
    rows = await db.execute(q)
    contacts: list[dict] = []
    for rule in rows.scalars().all():
        for contact in rule.notify_contacts or []:
            if contact not in contacts:
                contacts.append(contact)

    if not contacts:
        return TestNotificationResponse(
            delivered=False,
            detail="No alert contacts configured yet. Add one under Alerts before testing.",
        )

    message = (
        "This is a test message from Nightwatch confirming your alerts "
        "reach you. No action needed."
    )
    delivered_any = False
    for contact in contacts:
        ctype = contact.get("type")
        value = contact.get("value")
        if not value:
            continue
        if ctype == "whatsapp":
            ok = await notification_service.send_text_whatsapp(value, message)
        elif ctype == "email":
            ok = await notification_service.send_text_email(
                value, "Nightwatch test notification", message
            )
        else:
            continue
        delivered_any = delivered_any or ok

    return TestNotificationResponse(
        delivered=delivered_any,
        detail=(
            "Test notification sent."
            if delivered_any
            else "Could not deliver to any configured contact. Check WhatsApp/email settings."
        ),
    )
