"""Deliver queued alert actions with retry.

``alert_history`` doubles as the job queue: rule evaluation inserts one row
per action with ``status="queued"`` in the same transaction as the event, so
an event and its alerts are committed together or not at all. This module
claims due rows with ``FOR UPDATE SKIP LOCKED`` (safe with any number of API
processes), performs the action, and marks the row ``sent``, or reschedules it
with backoff, or marks it ``failed`` after ``MAX_ATTEMPTS``.

No broker: Postgres is already there and the volume is small.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import async_session_factory
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.services.alert_verification import REJECTED, verify_event
from app.services.notification_service import notification_service

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
# A siren that sounds a minute late is worse than none.
MAX_ATTEMPTS_BY_CHANNEL = {"siren": 2}
BASE_BACKOFF_SECONDS = 5
BATCH_SIZE = 20
POLL_INTERVAL_SECONDS = 2.0


def _verified_channels() -> set[str]:
    return {c.strip() for c in settings.alert_verify_channels.split(",") if c.strip()}


def backoff(attempts: int) -> timedelta:
    """5s, 10s, 20s, 40s ... after the Nth failed attempt."""
    return timedelta(seconds=BASE_BACKOFF_SECONDS * (2 ** max(attempts - 1, 0)))


EDGE_OUTPUT_SECONDS = 10


async def _edge_output(db: AsyncSession, event: Event, output: str) -> bool:
    """Ask the edge box that owns the event's camera to switch a local output
    (siren, strobe, relay) on for a few seconds. The box maps the output name
    to a LAN device; no device address or credential is stored in the cloud.
    """
    from app.api.agent_control import registry  # lazy: api layer imports services

    camera = await db.get(Camera, event.camera_id)
    if camera is None or camera.agent_id is None:
        return False
    try:
        await registry.send_command(
            camera.agent_id,
            {
                "type": "edge_output",
                "output": output,
                "duration_s": EDGE_OUTPUT_SECONDS,
                "event_id": str(event.id),
            },
        )
    except ConnectionError as exc:
        logger.info("edge output %s for event %s not delivered: %s", output, event.id, exc)
        return False
    return True


async def drain_once(db: AsyncSession, now: datetime | None = None) -> int:
    """Process one batch of due actions. Returns how many were attempted."""
    now = now or datetime.now(timezone.utc)
    rows = (
        (
            await db.execute(
                select(AlertHistory)
                .where(
                    AlertHistory.status == "queued",
                    or_(
                        AlertHistory.next_attempt_at.is_(None),
                        AlertHistory.next_attempt_at <= now,
                    ),
                )
                .order_by(AlertHistory.sent_at)
                .limit(BATCH_SIZE)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        event = await db.get(Event, row.event_id)
        rule = await db.get(AlertRule, row.rule_id) if row.rule_id else None
        row.attempts = (row.attempts or 0) + 1
        if event is None:
            row.status = "failed"
            row.last_error = "event no longer exists"
            continue
        if row.channel in _verified_channels() and await verify_event(db, event) == REJECTED:
            # Not delivered and not retried: Gemini looked and said no.
            row.status = "suppressed"
            row.last_error = f"Gemini did not confirm: {event.verification_reason or ''}"[:500]
            row.next_attempt_at = None
            continue
        try:
            if row.channel == "siren":
                ok = await _edge_output(db, event, row.recipient)
            else:
                ok = await notification_service.send(
                    channel=row.channel,
                    recipient=row.recipient,
                    event=event,
                    rule=rule,
                    webhook_url=rule.webhook_url if rule else None,
                )
            error = None if ok else "delivery returned failure"
        except Exception as exc:  # noqa: BLE001 — a provider bug must not kill the loop
            ok, error = False, f"{type(exc).__name__}: {exc}"[:500]

        if ok:
            row.status = "sent"
            row.delivered_at = datetime.now(timezone.utc)
            row.last_error = None
            row.next_attempt_at = None
        elif row.attempts >= MAX_ATTEMPTS_BY_CHANNEL.get(row.channel, MAX_ATTEMPTS):
            row.status = "failed"
            row.last_error = error
            logger.warning("action %s gave up after %d attempts: %s", row.id, row.attempts, error)
        else:
            row.last_error = error
            row.next_attempt_at = now + backoff(row.attempts)
    await db.flush()
    return len(rows)


async def drain_now() -> None:
    """Drain until no due work remains. Used right after event ingestion."""
    try:
        while True:
            async with async_session_factory() as db:
                n = await drain_once(db)
                await db.commit()
            if n < BATCH_SIZE:
                return
    except Exception:  # noqa: BLE001
        logger.exception("action drain failed")


async def run_forever(stop: asyncio.Event) -> None:
    """Background loop: picks up retries and anything an immediate drain missed."""
    while not stop.is_set():
        await drain_now()
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
