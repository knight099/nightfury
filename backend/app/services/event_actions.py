"""The three response actions: Acknowledge, False alarm, Sound siren.

Shared by the dashboard (logged-in user) and one-tap links in alert messages
(``via`` = the recipient the link was sent to, no user account).
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.event import Event


def acknowledge(event: Event, user_id: uuid.UUID | None = None, via: str | None = None) -> None:
    now = datetime.now(timezone.utc)
    if event.status in ("new", None):
        event.status = "acknowledged"
    if event.acknowledged_at is None:
        event.acknowledged_at = now
        event.acknowledged_by = user_id
    if via:
        _note(event, "acknowledged_via", via)


def false_alarm(event: Event, user_id: uuid.UUID | None = None, via: str | None = None) -> None:
    """Close the event and record the detection as wrong (training signal)."""
    now = datetime.now(timezone.utc)
    event.status = "dismissed"
    if event.acknowledged_at is None:
        event.acknowledged_at = now
        event.acknowledged_by = user_id
    event.resolved_at = now
    event.resolved_by = user_id
    event.feedback = "rejected"
    event.feedback_at = now
    event.feedback_by = user_id
    if via:
        _note(event, "false_alarm_via", via)


async def siren_outputs(db: AsyncSession, org_id: uuid.UUID) -> list[str]:
    """Siren/relay names the org has configured on any enabled rule."""
    rules = (
        await db.execute(
            select(AlertRule.notify_contacts).where(
                AlertRule.org_id == org_id,
                AlertRule.enabled.is_(True),
                AlertRule.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    names: list[str] = []
    for contacts in rules:
        for c in contacts or []:
            if c.get("type") == "siren" and c.get("value") and c["value"] not in names:
                names.append(c["value"])
    return names


def sound_siren(db: AsyncSession, event: Event, output: str, via: str | None = None) -> AlertHistory:
    """Queue an edge_output for the event's camera box; delivered by the dispatcher."""
    row = AlertHistory(
        org_id=event.org_id,
        rule_id=None,
        event_id=event.id,
        channel="siren",
        recipient=output,
        status="queued",
    )
    db.add(row)
    if via:
        _note(event, "siren_via", via)
    return row


def _note(event: Event, key: str, value: str) -> None:
    # Reassign so SQLAlchemy sees the JSONB change.
    extra = dict(event.metadata_extra or {})
    extra[key] = value[:200]
    event.metadata_extra = extra
