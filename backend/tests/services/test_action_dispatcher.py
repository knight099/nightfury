"""Alert actions are queued with the event and delivered with retry."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.agent import Agent
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.models.site import Site
from app.services import action_dispatcher
from app.services.alert_service import alert_service


async def _agent(db, org):
    agent = Agent(org_id=org.id, machine_id=f"m-{uuid.uuid4().hex[:8]}", pubkey="pk",
                  device_token_hash="x", status="online")
    db.add(agent)
    await db.flush()
    return agent


async def _setup(db, org, contacts, agent_id=None):
    site = Site(org_id=org.id, name="HQ", timezone="Asia/Kolkata")
    db.add(site)
    await db.flush()
    cam = Camera(org_id=org.id, site_id=site.id, name="Dock", ingest_mode="rtsp_pull",
                 rtsp_url="rtsp://10.0.0.5/s", agent_id=agent_id)
    db.add(cam)
    await db.flush()
    rule = AlertRule(org_id=org.id, name="r", event_types=["person"], notify_channels=[],
                     notify_contacts=contacts, cooldown_seconds=0)
    event = Event(org_id=org.id, camera_id=cam.id, site_id=site.id,
                  timestamp=datetime.now(timezone.utc), event_type="person", confidence=0.9,
                  severity="high", description="person", snapshot_url="gs://b/s.jpg")
    db.add_all([rule, event])
    await db.flush()
    return cam, rule, event


async def _rows(db):
    return (await db.execute(select(AlertHistory))).scalars().all()


@pytest.mark.asyncio
async def test_evaluate_event_only_enqueues(db_session, test_org, monkeypatch):
    sent = []

    async def fake_send(**kw):
        sent.append(kw)
        return True

    monkeypatch.setattr(action_dispatcher.notification_service, "send", fake_send)
    _, _, event = await _setup(db_session, test_org, [{"type": "sms", "value": "+911"}])

    assert await alert_service.evaluate_event(event, db_session) == 1
    rows = await _rows(db_session)
    assert [r.status for r in rows] == ["queued"]
    assert sent == []

    assert await action_dispatcher.drain_once(db_session) == 1
    await db_session.refresh(rows[0])
    assert rows[0].status == "sent"
    assert rows[0].delivered_at is not None
    assert rows[0].attempts == 1
    assert sent[0]["channel"] == "sms"


@pytest.mark.asyncio
async def test_failed_delivery_retries_with_backoff_then_gives_up(db_session, test_org, monkeypatch):
    async def failing_send(**kw):
        return False

    monkeypatch.setattr(action_dispatcher.notification_service, "send", failing_send)
    _, _, event = await _setup(db_session, test_org, [{"type": "email", "value": "a@x.com"}])
    await alert_service.evaluate_event(event, db_session)
    row = (await _rows(db_session))[0]

    now = datetime.now(timezone.utc)
    await action_dispatcher.drain_once(db_session, now=now)
    await db_session.refresh(row)
    assert row.status == "queued"
    assert row.next_attempt_at is not None and row.next_attempt_at > now

    # Not due yet: nothing is picked up.
    assert await action_dispatcher.drain_once(db_session, now=now) == 0

    t = now
    for _ in range(action_dispatcher.MAX_ATTEMPTS - 1):
        t += timedelta(hours=1)
        await action_dispatcher.drain_once(db_session, now=t)
    await db_session.refresh(row)
    assert row.status == "failed"
    assert row.attempts == action_dispatcher.MAX_ATTEMPTS
    assert row.last_error


@pytest.mark.asyncio
async def test_provider_exception_is_retried_not_crashing(db_session, test_org, monkeypatch):
    async def boom(**kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(action_dispatcher.notification_service, "send", boom)
    _, _, event = await _setup(db_session, test_org, [{"type": "whatsapp", "value": "+911"}])
    await alert_service.evaluate_event(event, db_session)
    await action_dispatcher.drain_once(db_session)
    row = (await _rows(db_session))[0]
    assert row.status == "queued"
    assert "provider down" in row.last_error


@pytest.mark.asyncio
async def test_siren_goes_to_cameras_edge_box(db_session, test_org, monkeypatch):
    from app.api import agent_control

    commands = []

    async def fake_send_command(aid, msg):
        commands.append((aid, msg))

    monkeypatch.setattr(agent_control.registry, "send_command", fake_send_command)
    agent = await _agent(db_session, test_org)
    agent_id = agent.id
    _, _, event = await _setup(db_session, test_org, [{"type": "siren", "value": "dock-1"}], agent_id)
    await alert_service.evaluate_event(event, db_session)
    await action_dispatcher.drain_once(db_session)

    assert commands == [(agent_id, {
        "type": "edge_output", "output": "dock-1",
        "duration_s": action_dispatcher.EDGE_OUTPUT_SECONDS, "event_id": str(event.id),
    })]


@pytest.mark.asyncio
async def test_siren_offline_box_gives_up_after_two_tries(db_session, test_org, monkeypatch):
    from app.api import agent_control

    async def offline(aid, msg):
        raise ConnectionError("agent not connected")

    monkeypatch.setattr(agent_control.registry, "send_command", offline)
    agent = await _agent(db_session, test_org)
    _, _, event = await _setup(db_session, test_org, [{"type": "siren", "value": "dock-1"}], agent.id)
    await alert_service.evaluate_event(event, db_session)

    t = datetime.now(timezone.utc)
    await action_dispatcher.drain_once(db_session, now=t)
    await action_dispatcher.drain_once(db_session, now=t + timedelta(hours=1))
    row = (await _rows(db_session))[0]
    assert row.status == "failed"
    assert row.attempts == 2

