"""Shared authorization and validation for API and assistant rule writes."""
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import permitted_site_ids, require_role, scope_to_sites
from app.core.egress import check_url_syntax
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.site import Site
from app.models.user import User
from app.schemas.alert import CreateAlertRuleRequest


def validate_webhook_url(url: str | None) -> None:
    if not url:
        return
    try:
        check_url_syntax(url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook URL") from exc


def validate_contacts(contacts: list[dict] | None) -> None:
    for contact in contacts or []:
        value = contact.get("value")
        if (contact.get("type") not in ("email", "whatsapp", "sms", "call", "siren", "webhook")
                or not isinstance(value, str) or not value.strip() or not value.isprintable()):
            raise HTTPException(status_code=400, detail="Invalid notification contact")
        if contact["type"] == "webhook":
            validate_webhook_url(value)


async def validate_rule_targets(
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
        q = select(Site.id).where(Site.id == site_id, Site.org_id == org_id, Site.deleted_at.is_(None))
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


async def create_authorized_rule(
    db: AsyncSession, user: User, body: CreateAlertRuleRequest
) -> AlertRule:
    require_role(user, "admin")
    await validate_rule_targets(db, user, user.org_id, body.site_id, body.cameras)
    validate_webhook_url(body.webhook_url)
    validate_contacts(body.notify_contacts)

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
    return rule
