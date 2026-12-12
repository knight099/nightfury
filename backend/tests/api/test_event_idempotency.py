"""Edge outbox retries: one event per client_event_id; backlog reported."""
import pytest
from sqlalchemy import func, select

from app.models.agent import Agent
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.event import Event
from tests.api.test_security_fixes import _agent, _camera, _event_body, _org, _site


@pytest.mark.asyncio
async def test_retried_event_is_stored_and_alerted_once(client, db_session):
    org = await _org(db_session, "A")
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, await _site(db_session, org), agent)
    db_session.add(AlertRule(org_id=org.id, name="r", event_types=["person"], notify_channels=["sms"],
                             notify_contacts=[{"type": "sms", "value": "+911"}], cooldown_seconds=0))
    await db_session.flush()
    body = {**_event_body(cam.id), "client_event_id": "evt-123"}
    auth = {"Authorization": f"Bearer {token}"}

    first = await client.post("/internal/events", json=body, headers=auth)
    again = await client.post("/internal/events", json=body, headers=auth)
    assert first.status_code == 201 and again.status_code == 201
    assert again.json()["event_id"] == first.json()["event_id"]
    assert again.json()["duplicate"] is True
    assert (await db_session.execute(select(func.count()).select_from(Event))).scalar() == 1
    assert (await db_session.execute(select(func.count()).select_from(AlertHistory))).scalar() == 1


@pytest.mark.asyncio
async def test_same_client_id_in_another_org_is_a_different_event(client, db_session):
    a, b = await _org(db_session, "A"), await _org(db_session, "B")
    agent_a, tok_a = await _agent(db_session, a)
    agent_b, tok_b = await _agent(db_session, b)
    cam_a = await _camera(db_session, a, await _site(db_session, a), agent_a)
    cam_b = await _camera(db_session, b, await _site(db_session, b), agent_b)
    r1 = await client.post("/internal/events", json={**_event_body(cam_a.id), "client_event_id": "x"},
                           headers={"Authorization": f"Bearer {tok_a}"})
    r2 = await client.post("/internal/events", json={**_event_body(cam_b.id), "client_event_id": "x"},
                           headers={"Authorization": f"Bearer {tok_b}"})
    assert r1.json()["event_id"] != r2.json()["event_id"]
    assert "duplicate" not in r2.json()


@pytest.mark.asyncio
async def test_heartbeat_reports_event_backlog(client, db_session):
    org = await _org(db_session, "A")
    agent, token = await _agent(db_session, org)
    r = await client.post("/internal/heartbeat", headers={"Authorization": f"Bearer {token}"}, json={
        "cameras": [], "event_backlog": {"pending": 7, "oldest_seconds": 420, "bytes": 1024, "dropped": 0},
    })
    assert r.status_code == 200, r.text
    await db_session.refresh(agent)
    assert agent.event_backlog == 7
    assert agent.event_backlog_oldest_seconds == 420
