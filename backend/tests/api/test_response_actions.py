"""Incident grouping, siren endpoint, and one-tap response links."""
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.models.site import Site
from app.services import quick_actions
from app.services.alert_service import alert_service


async def _world(db, org, contacts=None):
    site = Site(org_id=org.id, name="HQ", timezone="Asia/Kolkata")
    db.add(site)
    await db.flush()
    cam = Camera(org_id=org.id, site_id=site.id, name="Gate", ingest_mode="rtsp_pull",
                 rtsp_url="rtsp://10.0.0.5/s")
    db.add(cam)
    await db.flush()
    rule = AlertRule(
        org_id=org.id, name="r", event_types=["person"], notify_channels=[],
        notify_contacts=contacts or [
            {"type": "sms", "value": "+911"},
            {"type": "siren", "value": "gate-siren"},
        ],
        cooldown_seconds=0,
    )
    db.add(rule)
    await db.flush()
    return site, cam


def _event(org, site, cam, zone=None):
    return Event(org_id=org.id, camera_id=cam.id, site_id=site.id,
                 timestamp=datetime.now(timezone.utc), event_type="person", confidence=0.9,
                 severity="high", description="person", snapshot_url="gs://b/s.jpg",
                 metadata_extra={"zone": zone} if zone else {})


@pytest.mark.asyncio
async def test_second_event_in_window_joins_incident(db_session, test_org):
    site, cam = await _world(db_session, test_org)
    first, second = _event(test_org, site, cam), _event(test_org, site, cam)
    db_session.add_all([first, second])
    await db_session.flush()

    assert await alert_service.evaluate_event(first, db_session) == 2
    assert await alert_service.evaluate_event(second, db_session) == 0
    assert second.metadata_extra["incident_of"] == str(first.id)
    rows = (await db_session.execute(select(AlertHistory))).scalars().all()
    assert {r.event_id for r in rows} == {first.id}


@pytest.mark.asyncio
async def test_same_zone_on_another_camera_is_same_incident(db_session, test_org):
    site, cam = await _world(db_session, test_org)
    cam2 = Camera(org_id=test_org.id, site_id=site.id, name="Gate 2", ingest_mode="rtsp_pull",
                  rtsp_url="rtsp://10.0.0.6/s")
    db_session.add(cam2)
    await db_session.flush()
    a, b = _event(test_org, site, cam, "entrance"), _event(test_org, site, cam2, "entrance")
    db_session.add_all([a, b])
    await db_session.flush()
    assert await alert_service.evaluate_event(a, db_session) == 2
    assert await alert_service.evaluate_event(b, db_session) == 0


@pytest.mark.asyncio
async def test_dashboard_siren_queues_edge_output(auth_client, db_session, test_org):
    site, cam = await _world(db_session, test_org)
    ev = _event(test_org, site, cam)
    db_session.add(ev)
    await db_session.flush()

    assert (await auth_client.get(f"/api/events/{ev.id}/sirens")).json() == {"sirens": ["gate-siren"]}
    assert (await auth_client.post(f"/api/events/{ev.id}/siren", json={"output": "other"})).status_code == 400
    resp = await auth_client.post(f"/api/events/{ev.id}/siren", json={"output": "gate-siren"})
    assert resp.status_code == 202
    row = (await db_session.execute(select(AlertHistory))).scalar_one()
    assert (row.channel, row.recipient, row.status) == ("siren", "gate-siren", "queued")


def test_token_roundtrip_and_tamper_and_expiry():
    eid = uuid.uuid4()
    tok = quick_actions.make_token(eid, "+911")
    assert quick_actions.read_token(tok) == (eid, "+911")
    body, sig = tok.split(".")
    assert quick_actions.read_token(body + "." + ("A" if sig[0] != "A" else "B") + sig[1:]) is None
    old = quick_actions.make_token(eid, "+911", now=time.time() - 2 * quick_actions.TOKEN_TTL_SECONDS)
    assert quick_actions.read_token(old) is None
    assert quick_actions.read_token("garbage") is None


@pytest.mark.asyncio
async def test_quick_link_view_and_actions(client, db_session, test_org):
    site, cam = await _world(db_session, test_org)
    ev = _event(test_org, site, cam)
    db_session.add(ev)
    await db_session.flush()
    tok = quick_actions.make_token(ev.id, "+911")

    view = await client.get(f"/api/quick/{tok}")
    assert view.status_code == 200
    assert view.json()["camera_name"] == "Gate"
    assert view.json()["sirens"] == ["gate-siren"]
    assert ev.status == "new"  # opening the link changes nothing

    r = await client.post(f"/api/quick/{tok}", json={"action": "acknowledge"})
    assert r.json()["status"] == "acknowledged"
    assert ev.metadata_extra["acknowledged_via"] == "link:+911"

    r = await client.post(f"/api/quick/{tok}", json={"action": "siren", "output": "nope"})
    assert r.status_code == 400
    r = await client.post(f"/api/quick/{tok}", json={"action": "siren", "output": "gate-siren"})
    assert r.status_code == 200

    r = await client.post(f"/api/quick/{tok}", json={"action": "false_alarm"})
    assert r.json()["status"] == "dismissed"
    assert r.json()["feedback"] == "rejected"


@pytest.mark.asyncio
async def test_quick_link_invalid_token(client):
    assert (await client.get("/api/quick/not-a-token")).status_code == 404
