"""Setup runs charge the AI budget; suggested alerts can be applied per camera."""
import uuid

import pytest

from app.config import settings
from app.models.agent import Agent
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.camera_setup import CameraSetupProposal, SetupRun
from app.models.site import Site


async def _seed(db, org, n=1):
    agent = Agent(org_id=org.id, machine_id=f"m-{uuid.uuid4().hex[:8]}", pubkey="pk", device_token_hash="x", status="active")
    site = Site(org_id=org.id, name="Plant")
    db.add_all([agent, site])
    await db.flush()
    cams = []
    for i in range(n):
        c = Camera(org_id=org.id, site_id=site.id, name=f"Cam{i}", ingest_mode="rtsp_pull",
                   rtsp_url="rtsp://10.0.0.2/x", agent_id=agent.id, enabled_events=["person", "vehicle"])
        db.add(c)
        cams.append(c)
    await db.flush()
    return site, cams


async def _approved_proposal(db, org, site, cam, suggestion):
    run = SetupRun(org_id=org.id, site_id=site.id, status="running", camera_count=1)
    db.add(run)
    await db.flush()
    p = CameraSetupProposal(org_id=org.id, site_id=site.id, camera_id=cam.id, run_id=run.id,
                            status="approved", proposal={"suggested_alert": suggestion})
    db.add(p)
    await db.flush()
    return p


@pytest.mark.asyncio
async def test_setup_run_charges_budget_and_refuses_when_spent(auth_client, db_session, test_org, monkeypatch):
    monkeypatch.setattr(settings, "digest_daily_spend_cap_usd", 0.012)
    monkeypatch.setattr(settings, "setup_run_cost_per_camera_usd", 0.005)
    site, cams = await _seed(db_session, test_org, n=2)
    ids = [str(c.id) for c in cams]
    r1 = await auth_client.post(f"/api/sites/{site.id}/setup-runs", json={"camera_ids": ids})
    assert r1.status_code == 201, r1.text          # 0.010 of 0.012
    r2 = await auth_client.post(f"/api/sites/{site.id}/setup-runs", json={"camera_ids": ids})
    assert r2.status_code == 429                    # would be 0.020


@pytest.mark.asyncio
async def test_apply_suggested_alert_creates_camera_scoped_rule(auth_client, db_session, test_org):
    site, (cam,) = await _seed(db_session, test_org)
    p = await _approved_proposal(db_session, test_org, site, cam,
                                 {"event_types": ["person", "fire"], "min_severity": "bogus"})
    r = await auth_client.post(f"/api/setup-proposals/{p.id}/apply-alert",
                               json={"notify_contacts": [{"type": "sms", "value": "+15005550006"}]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["event_types"] == ["person"]       # "fire" isn't enabled on this camera
    assert body["min_severity"] == "medium"         # invalid model output replaced
    assert body["cameras"] == [str(cam.id)]
    assert body["site_id"] == str(site.id)
    again = await auth_client.post(f"/api/setup-proposals/{p.id}/apply-alert",
                                   json={"notify_contacts": [{"type": "sms", "value": "+1"}]})
    assert again.status_code == 409


@pytest.mark.asyncio
async def test_apply_alert_requires_approval_and_contacts(auth_client, db_session, test_org):
    site, (cam,) = await _seed(db_session, test_org)
    p = await _approved_proposal(db_session, test_org, site, cam, {"event_types": ["person"], "min_severity": "low"})
    r = await auth_client.post(f"/api/setup-proposals/{p.id}/apply-alert", json={"notify_contacts": []})
    assert r.status_code == 400
    p.status = "proposed"
    await db_session.flush()
    r = await auth_client.post(f"/api/setup-proposals/{p.id}/apply-alert",
                               json={"notify_contacts": [{"type": "sms", "value": "+1"}]})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_apply_alert_other_org_is_404(auth_client, db_session, test_org):
    from app.models.organization import Organization
    other = Organization(name="Other", slug=f"o-{uuid.uuid4().hex[:6]}")
    db_session.add(other)
    await db_session.flush()
    site, (cam,) = await _seed(db_session, other)
    p = await _approved_proposal(db_session, other, site, cam, {"event_types": ["person"], "min_severity": "low"})
    r = await auth_client.post(f"/api/setup-proposals/{p.id}/apply-alert",
                               json={"notify_contacts": [{"type": "sms", "value": "+1"}]})
    assert r.status_code == 404
