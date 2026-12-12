"""GET /api/metrics/ops: event-to-alert latency, rule noise, box load."""
from datetime import datetime, timedelta, timezone

from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.event import Event
from app.models.organization import Organization
from tests.api.test_security_fixes import _agent, _camera, _site


def _event(org, cam, ts, feedback=None):
    return Event(org_id=org.id, camera_id=cam.id, site_id=cam.site_id, timestamp=ts, event_type="person",
                 confidence=0.9, severity="low", description="d", bounding_boxes=[], snapshot_url="gs://s",
                 feedback=feedback)


def _row(org, rule, event, status="sent", delivered=None, rung=None):
    return AlertHistory(org_id=org.id, rule_id=rule.id, event_id=event.id, channel="sms", recipient="+1",
                        status=status, delivered_at=delivered, escalation_rung=rung)


async def test_ops_metrics(auth_client, db_session, test_org):
    now = datetime.now(timezone.utc)
    agent, _ = await _agent(db_session, test_org)
    agent.cpu_percent, agent.memory_used_mb, agent.memory_total_mb = 60.0, 3000, 8000
    site = await _site(db_session, test_org)
    cam = await _camera(db_session, test_org, site, agent)
    await _camera(db_session, test_org, site, agent)
    noisy = AlertRule(org_id=test_org.id, name="noisy", event_types=["person"], notify_channels=["sms"],
                      notify_contacts=[{"type": "sms", "value": "+1"}])
    quiet = AlertRule(org_id=test_org.id, name="quiet", event_types=["vehicle"], notify_channels=["sms"],
                      notify_contacts=[{"type": "sms", "value": "+1"}])
    db_session.add_all([noisy, quiet])
    await db_session.flush()

    events = []
    for i, (lag, feedback) in enumerate([(2, "rejected"), (4, "approved"), (6, None), (40, "rejected")]):
        ts = now - timedelta(minutes=10 + i)
        e = _event(test_org, cam, ts, feedback)
        db_session.add(e)
        await db_session.flush()
        db_session.add(_row(test_org, noisy, e, delivered=ts + timedelta(seconds=lag)))
        events.append(e)
    # Excluded from latency: an escalation rung, a queued row, a shadow row.
    db_session.add(_row(test_org, noisy, events[0], delivered=now, rung=1))
    db_session.add(_row(test_org, noisy, events[1], status="queued"))
    db_session.add(_row(test_org, noisy, events[2], status="shadow"))
    # Another org's data never shows up.
    other = Organization(name="Other", slug="other-ops")
    db_session.add(other)
    await db_session.flush()
    other_agent, _ = await _agent(db_session, other)
    await db_session.flush()

    resp = await auth_client.get("/api/metrics/ops?days=7")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    lat = body["event_to_alert"]
    assert lat["samples"] == 4
    assert lat["p50_seconds"] == 5.0
    assert 30 < lat["p95_seconds"] <= 40

    by_name = {r["name"]: r for r in body["rules"]}
    assert body["rules"][0]["name"] == "noisy"
    assert by_name["noisy"]["events_matched"] == 4
    assert by_name["noisy"]["events_reviewed"] == 3
    assert by_name["noisy"]["false_alarms"] == 2
    assert by_name["noisy"]["false_alarm_rate"] == 0.667
    assert by_name["quiet"]["events_matched"] == 0
    assert by_name["quiet"]["false_alarm_rate"] is None

    assert [b["agent_id"] for b in body["boxes"]] == [str(agent.id)]
    box = body["boxes"][0]
    assert box["cameras"] == 2
    assert box["cpu_percent_per_camera"] == 30.0
    assert box["memory_mb_per_camera"] == 1500.0


async def test_heartbeat_stores_system_load(client, db_session, test_org):
    agent, token = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, await _site(db_session, test_org), agent)
    resp = await client.post("/internal/heartbeat", headers={"Authorization": f"Bearer {token}"}, json={
        "worker_id": "w", "cameras": [{"camera_id": str(cam.id), "status": "online"}],
        "system": {"cpu_percent": 42.5, "memory_used_mb": 900, "memory_total_mb": 4000},
    })
    assert resp.status_code == 200, resp.text
    await db_session.refresh(agent)
    assert (agent.cpu_percent, agent.memory_used_mb, agent.memory_total_mb) == (42.5, 900, 4000)
