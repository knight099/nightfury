"""Shadow rules match and record, but never deliver or escalate."""
import pytest
from sqlalchemy import select

from app.models.alert_history import AlertHistory
from app.services import action_dispatcher
from app.services.alert_service import alert_service
from tests.services.test_action_dispatcher import _setup


@pytest.mark.asyncio
async def test_shadow_rule_records_without_sending(db_session, test_org, monkeypatch):
    sent = []

    async def fake_send(**kw):
        sent.append(kw)
        return True

    monkeypatch.setattr(action_dispatcher.notification_service, "send", fake_send)
    _, rule, event = await _setup(db_session, test_org, [{"type": "sms", "value": "+911"}])
    rule.mode = "shadow"
    await db_session.flush()

    assert await alert_service.evaluate_event(event, db_session) == 0
    rows = (await db_session.execute(select(AlertHistory))).scalars().all()
    assert [r.status for r in rows] == ["shadow"]
    assert await action_dispatcher.drain_once(db_session) == 0
    assert sent == []


@pytest.mark.asyncio
async def test_rules_api_reports_shadow_matches_and_goes_live(auth_client, db_session, test_org):
    _, rule, event = await _setup(db_session, test_org, [{"type": "sms", "value": "+911"}])
    rule.mode = "shadow"
    await db_session.flush()
    await alert_service.evaluate_event(event, db_session)

    body = (await auth_client.get("/api/alerts/rules")).json()
    assert body[0]["mode"] == "shadow"
    assert body[0]["shadow_matches_7d"] == 1

    hist = (await auth_client.get("/api/alerts/history")).json()
    assert hist == []
    hist = (await auth_client.get("/api/alerts/history?include_shadow=true")).json()
    assert [h["status"] for h in hist] == ["shadow"]

    r = await auth_client.patch(f"/api/alerts/rules/{rule.id}", json={"mode": "live"})
    assert r.status_code == 200 and r.json()["mode"] == "live"
    bad = await auth_client.patch(f"/api/alerts/rules/{rule.id}", json={"mode": "quiet"})
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_create_rule_defaults_live(auth_client):
    r = await auth_client.post("/api/alerts/rules", json={
        "name": "n", "notify_channels": ["sms"], "notify_contacts": [{"type": "sms", "value": "+1"}],
    })
    assert r.status_code == 201, r.text
    assert r.json()["mode"] == "live"
    assert r.json()["shadow_matches_7d"] is None
