"""Power notices from a customer's own PC: asleep / off / awake."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.agent import Agent
from app.services import agent_power, fleet_health

NOW = datetime(2026, 12, 13, 7, 45, tzinfo=timezone.utc)


async def _agent(db, org, **kw):
    a = Agent(org_id=org.id, machine_id=f"m-{uuid.uuid4().hex[:8]}", pubkey="pk",
              device_token_hash="x", status="online", **kw)
    db.add(a)
    await db.commit()
    return a


@pytest.mark.asyncio
async def test_notices_recorded(db_session, test_org):
    a = await _agent(db_session, test_org)
    assert a.power_state == "awake"
    assert await agent_power.record_notice(db_session, a.id, {"state": "asleep", "at": "2026-12-13T02:10:00Z"}, NOW)
    await db_session.refresh(a)
    assert a.power_state == "asleep" and a.power_changed_at == datetime(2026, 12, 13, 2, 10, tzinfo=timezone.utc)
    assert await agent_power.record_notice(db_session, a.id, {
        "state": "awake", "at": "2026-12-13T07:45:00Z", "slept_seconds": 20100,
        "slept_from": "2026-12-13T02:10:00Z"}, NOW)
    await db_session.refresh(a)
    assert a.power_state == "awake" and a.last_sleep_seconds == 20100
    assert a.last_sleep_from == datetime(2026, 12, 13, 2, 10, tzinfo=timezone.utc)
    # Malformed or unknown: ignored, nothing changes.
    assert not await agent_power.record_notice(db_session, a.id, {"state": "hibernating"}, NOW)
    assert not await agent_power.record_notice(db_session, uuid.uuid4(), {"state": "off"}, NOW)
    # A box clock in the future is clamped to now.
    await agent_power.record_notice(db_session, a.id, {"state": "off", "at": "2030-01-01T00:00:00Z"}, NOW)
    await db_session.refresh(a)
    assert a.power_state == "off" and a.power_changed_at == NOW


def test_heartbeat_sets_awake_after_settling():
    a = Agent(power_state="asleep", power_changed_at=NOW)
    agent_power.mark_awake(a, NOW + timedelta(seconds=5))  # heartbeat already in flight
    assert a.power_state == "asleep"
    agent_power.mark_awake(a, NOW + timedelta(seconds=60))
    assert a.power_state == "awake"


@pytest.mark.asyncio
async def test_coverage_alert_says_asleep(db_session, test_org, monkeypatch):
    test_org.whatsapp_alert_contacts = [{"number": "+10000000000", "enabled": True}]
    await db_session.commit()
    asleep = await _agent(db_session, test_org, last_seen_at=NOW - timedelta(minutes=30),
                          power_state="asleep", power_changed_at=NOW - timedelta(minutes=30))
    dead = await _agent(db_session, test_org, last_seen_at=NOW - timedelta(minutes=30))
    sent = []

    async def fake_send(number, message):
        sent.append(message)

    monkeypatch.setattr(fleet_health.notification_service, "send_text_whatsapp", fake_send)
    assert await fleet_health.sweep(db_session, NOW) == 2
    by_box = {m.split("'")[1]: m for m in sent}
    assert "went to sleep" in by_box[asleep.machine_id]
    assert "stopped reporting" in by_box[dead.machine_id]
    # Failover still happens: an asleep box watches nothing.
    await db_session.refresh(asleep)
    assert asleep.status == "offline"
