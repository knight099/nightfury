"""The escalation ladder only climbs from a live first notification."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.alert_history import AlertHistory
from app.services import alert_escalation
from app.services.alert_service import alert_service
from tests.services.test_action_dispatcher import _setup

LADDER = [{"after_seconds": 60, "channels": ["call"], "contacts": [{"type": "call", "value": "+912"}]}]


async def _rungs(db):
    rows = (await db.execute(select(AlertHistory).where(AlertHistory.escalation_rung.isnot(None)))).scalars().all()
    return len(rows)


@pytest.mark.asyncio
async def test_live_rule_escalates_unacknowledged_event(db_session, test_org):
    _, rule, event = await _setup(db_session, test_org, [{"type": "sms", "value": "+911"}])
    rule.escalation = LADDER
    await db_session.flush()
    await alert_service.evaluate_event(event, db_session)
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert await alert_escalation.sweep(db_session, now=later) == 1
    assert await alert_escalation.sweep(db_session, now=later) == 0


@pytest.mark.asyncio
async def test_rule_gone_live_does_not_escalate_events_it_never_sent(db_session, test_org):
    _, rule, event = await _setup(db_session, test_org, [{"type": "sms", "value": "+911"}])
    rule.escalation = LADDER
    rule.mode = "shadow"
    await db_session.flush()
    await alert_service.evaluate_event(event, db_session)
    rule.mode = "live"
    await db_session.flush()
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert await alert_escalation.sweep(db_session, now=later) == 0
    assert await _rungs(db_session) == 0
