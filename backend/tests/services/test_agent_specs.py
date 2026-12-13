"""Task agents: compile with nwagent, place on a node, run reports, events."""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.agent import Agent
from app.models.agent_spec import AgentDeployment, AgentSpecRow
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.models.site import Site
from app.services import agent_specs
from app.services.assistant import registry
from app.services.assistant.tools import control
from app.services.device_token_service import DeviceTokenService

pytest.importorskip("nwagent")


async def _site(db, org_id, cams=2, agent=True):
    site = Site(org_id=org_id, name="Plant", timezone="UTC")
    db.add(site)
    await db.flush()
    token = None
    node = None
    if agent:
        token, hashed, _ = DeviceTokenService.mint()
        node = Agent(org_id=org_id, machine_id=f"m-{uuid.uuid4().hex[:8]}", pubkey="pk",
                     device_token_hash=hashed, status="online", site_id=site.id)
        db.add(node)
        await db.flush()
    cameras = [
        Camera(org_id=org_id, site_id=site.id, name=f"Dock {i}", ingest_mode="rtsp_pull",
               rtsp_url=f"rtsp://10.0.0.{i}/s", agent_id=node.id if node else None)
        for i in range(1, cams + 1)
    ]
    db.add_all(cameras)
    await db.flush()
    return site, node, token, cameras


def _spec(cameras, **extra):
    return {
        "agent": "forklift-safety",
        "sources": [str(c.id) for c in cameras],
        "calibration": {str(c.id): {"px_per_m": 100} for c in cameras},
        "rules": [{"id": "near", "severity": "high",
                   "when": {"proximity": {"a": "person", "b": "forklift", "max_m": 2, "for_s": 0.5}}}],
        **extra,
    }


async def test_validate_endpoint_reports_paths(auth_client):
    bad = {"agent": "x", "sources": ["a"], "rules": [{"id": "r", "when": {"line_cross": {"line": "nope", "class": "car"}}}]}
    r = await auth_client.post("/api/agent-specs/validate", json={"spec": bad})
    assert r.status_code == 200 and r.json()["valid"] is False
    assert any(i["path"] == "rules[0].when.line" for i in r.json()["issues"])
    ok = await auth_client.post("/api/agent-specs/validate", json={"spec": "agent: a\nsources: [mic]\nrules:\n  - id: bang\n    when: {audio_event: {onset: true}}\n"})
    assert ok.json()["valid"] is True and "Never calls cloud AI" in ok.json()["summary"]


async def test_create_place_assign_report(db_session, test_user, auth_client, client):
    site, node, token, cams = await _site(db_session, test_user.org_id)
    r = await auth_client.post("/api/agent-specs", json={"site_id": str(site.id), "spec": _spec(cams)})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "shadow" and body["deployment"] == "pending" and body["node_id"] == str(node.id)

    h = {"Authorization": f"Bearer {token}"}
    a = await client.get("/internal/assignments", headers=h)
    assert a.status_code == 200
    plans = a.json()["agents"]
    assert len(plans) == 1 and plans[0]["plan"]["hash"] == body["plan_hash"]

    hb = await client.post("/internal/heartbeat", headers=h, json={
        "cameras": [], "agents": [{"id": body["id"], "plan_hash": body["plan_hash"], "emitted": 3, "muted": 0}]})
    assert hb.status_code == 200
    dep = (await db_session.scalars(select(AgentDeployment))).one()
    await db_session.refresh(dep)
    assert dep.state == "running" and dep.emitted == 3

    paused = await auth_client.post(f"/api/agent-specs/{body['id']}/status", json={"status": "paused"})
    assert paused.json()["deployment"] == "stopped"
    a2 = await client.get("/internal/assignments", headers=h)
    assert a2.json()["agents"] == []


async def test_split_and_unplaced(db_session, test_user, auth_client):
    site, node, _, cams = await _site(db_session, test_user.org_id)
    other = Agent(org_id=test_user.org_id, machine_id="m-other", pubkey="pk", device_token_hash="x",
                  status="online", site_id=site.id)
    db_session.add(other)
    await db_session.flush()
    cams[1].agent_id = other.id
    await db_session.flush()
    r = await auth_client.post("/api/agent-specs", json={"site_id": str(site.id), "spec": _spec(cams)})
    assert r.json()["deployment"] == "split"
    cams[1].agent_id = None
    await db_session.flush()
    await agent_specs.sync_site(db_session, test_user.org_id, site.id)
    dep = (await db_session.scalars(select(AgentDeployment))).one()
    assert dep.state == "unplaced"
    cams[1].agent_id = node.id
    await db_session.flush()
    await agent_specs.sync_site(db_session, test_user.org_id, site.id)
    await db_session.refresh(dep)
    assert dep.state == "pending" and dep.node_id == node.id


async def test_foreign_camera_rejected(db_session, test_user, auth_client):
    site, _, _, cams = await _site(db_session, test_user.org_id)
    spec = _spec(cams)
    foreign = str(uuid.uuid4())
    spec["sources"].append(foreign)
    spec["calibration"][foreign] = {"px_per_m": 100}
    r = await auth_client.post("/api/agent-specs", json={"site_id": str(site.id), "spec": spec})
    assert r.status_code == 404, r.text


async def test_viewer_cannot_create(db_session, test_user, auth_client):
    site, _, _, cams = await _site(db_session, test_user.org_id)
    test_user.role = "viewer"
    r = await auth_client.post("/api/agent-specs", json={"site_id": str(site.id), "spec": _spec(cams)})
    assert r.status_code == 403


async def test_shadow_agent_events_do_not_alert(db_session, test_user, auth_client, client):
    site, node, token, cams = await _site(db_session, test_user.org_id)
    created = (await auth_client.post("/api/agent-specs", json={"site_id": str(site.id), "spec": _spec(cams)})).json()
    db_session.add(AlertRule(org_id=test_user.org_id, name="all", event_types=["near"], notify_channels=["email"],
                             notify_contacts=[{"type": "email", "value": "a@b.co"}], cooldown_seconds=0))
    await db_session.flush()
    h = {"Authorization": f"Bearer {token}"}

    def event(cid):
        return {"camera_id": str(cams[0].id), "timestamp": datetime.now(timezone.utc).isoformat(),
                "event_type": "near", "confidence": 0.9, "severity": "high", "description": "forklift near person",
                "client_event_id": cid, "snapshot_url": "gs://b/s.webp", "metadata_extra": {"agent_spec_id": created["id"], "rule_id": "near"}}

    r = await client.post("/internal/events", headers=h, json=event("e1"))
    assert r.status_code in (200, 201), r.text
    assert r.json()["alerts_triggered"] == 0
    ev = (await db_session.scalars(select(Event))).one()
    assert ev.metadata_extra["agent_shadow"] is True

    await auth_client.post(f"/api/agent-specs/{created['id']}/status", json={"status": "live"})
    r2 = await client.post("/internal/events", headers=h, json=event("e2"))
    assert r2.json()["alerts_triggered"] == 1


async def test_controller_proposes_agent(db_session, test_user, auth_client):
    site, _, _, cams = await _site(db_session, test_user.org_id)
    ctx = registry.ToolContext(db_session, test_user, test_user.org_id, uuid.uuid4())
    bad = await control.propose_agent(ctx, str(site.id), {"agent": "x", "sources": [], "rules": []})
    assert "invalid" in bad["error"]
    check = await control.check_agent_spec(ctx, _spec(cams))
    assert check["valid"] is True
    out = await control.propose_agent(ctx, str(site.id), _spec(cams))
    assert out["risk"] == "medium"
    assert "Dock 1" in out["summary"] and "shadow mode" in out["summary"] and "near [high]" in out["summary"]
    assert not (await db_session.scalars(select(AgentSpecRow))).all()
    r = await auth_client.post(f"/api/assistant/proposals/{out['proposal_id']}/apply")
    assert r.status_code == 200, r.text
    row = (await db_session.scalars(select(AgentSpecRow))).one()
    live = await control.propose_agent_status(ctx, str(row.id), "live")
    assert live["risk"] == "high" and "forklift-safety" in live["summary"]
    assert (await auth_client.post(f"/api/assistant/proposals/{live['proposal_id']}/apply")).status_code == 200
    await db_session.refresh(row)
    assert row.status == "live"
    listed = await control.get_task_agents(ctx)
    assert listed["agents"][0]["name"] == "forklift-safety"


async def test_internal_time_for_clock_sync(db_session, test_user, client):
    import time

    site, node, token, cams = await _site(db_session, test_user.org_id)
    r = await client.get("/internal/time", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    body = r.json()
    assert body["t2"] >= body["t1"] and abs(body["t1"] - time.time() * 1000) < 5000
    assert (await client.get("/internal/time")).status_code in (401, 403)
