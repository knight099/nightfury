"""Cross-camera re-identification: opt-in storage, matching, switch-off."""
import math
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.models.camera_connection import CameraConnection
from app.models.event import Event
from app.models.person_sighting import PersonSighting
from tests.api.test_security_fixes import _agent, _camera, _event_body, _org, _site


def _vec(*hot, dims=16, noise=0.0):
    v = [noise] * dims
    for i in hot:
        v[i] = 1.0
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


RED_JACKET = _vec(0, 1)
RED_JACKET_ELSEWHERE = _vec(0, 1, noise=0.08)   # cos ~0.95
BLUE_SHIRT = _vec(5, 6)


def _appearance(vec, model="stripes-v1"):
    return [{"bbox": [10, 20, 60, 180], "model": model, "vector": vec}]


async def _ingest(client, token, cam, ts, appearance, **extra):
    body = {**_event_body(cam.id), "timestamp": ts.isoformat(), "appearance": appearance, **extra}
    r = await client.post("/internal/events", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 201, r.text
    return r.json()["event_id"]


async def test_vectors_are_stored_only_when_the_org_turned_reid_on(client, db_session):
    org = await _org(db_session, "R")
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, await _site(db_session, org), agent)
    now = datetime.now(timezone.utc)

    await _ingest(client, token, cam, now, _appearance(RED_JACKET))
    assert (await db_session.execute(select(func.count()).select_from(PersonSighting))).scalar() == 0

    org.settings = {"reid_enabled": True}
    await db_session.flush()
    bad = [{"bbox": [1, 2], "model": "m", "vector": RED_JACKET}, {"bbox": [1, 2, 3, 4], "model": "m", "vector": [0] * 16},
           {"bbox": [1, 2, 3, 4], "model": "m", "vector": ["x"] * 16}, "junk"]
    await _ingest(client, token, cam, now, _appearance(RED_JACKET) + bad)
    rows = (await db_session.execute(select(PersonSighting))).scalars().all()
    assert len(rows) == 1 and abs(sum(x * x for x in rows[0].embedding) - 1) < 1e-3


async def test_assignments_carry_the_switch(client, db_session):
    org = await _org(db_session, "S")
    agent, token = await _agent(db_session, org)
    await _camera(db_session, org, await _site(db_session, org), agent)
    org.settings = {"reid_enabled": True}
    await db_session.flush()
    r = await client.get("/internal/assignments", headers={"Authorization": f"Bearer {token}"})
    assert r.json()["assignments"][0]["reid"] is True


async def test_matches_across_cameras(auth_client, client, db_session, test_org):
    test_org.settings = {"reid_enabled": True}
    site = await _site(db_session, test_org)
    agent, token = await _agent(db_session, test_org)
    gate, lobby, dock = (
        await _camera(db_session, test_org, site, agent), await _camera(db_session, test_org, site, agent),
        await _camera(db_session, test_org, site, agent))
    a, b = sorted([gate.id, lobby.id])
    db_session.add(CameraConnection(org_id=test_org.id, site_id=site.id, camera_a_id=a, camera_b_id=b))
    other_site = await _site(db_session, test_org, "Branch")
    far = await _camera(db_session, test_org, other_site, agent)
    await db_session.flush()
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)

    seed = await _ingest(client, token, gate, t0, _appearance(RED_JACKET))
    hit = await _ingest(client, token, lobby, t0 + timedelta(minutes=3), _appearance(RED_JACKET_ELSEWHERE))
    await _ingest(client, token, dock, t0 + timedelta(minutes=5), _appearance(BLUE_SHIRT))           # looks different
    await _ingest(client, token, dock, t0 + timedelta(hours=3), _appearance(RED_JACKET))             # outside window
    await _ingest(client, token, far, t0 + timedelta(minutes=4), _appearance(RED_JACKET))            # other site
    await _ingest(client, token, dock, t0 + timedelta(minutes=6), _appearance(RED_JACKET, "onnx:x")) # other model

    r = await auth_client.get(f"/api/events/{seed}/appearance-matches")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["enabled"] and body["people"] == 1 and "not identity" in body["caveat"]
    assert [m["event_id"] for m in body["matches"]] == [hit]
    m = body["matches"][0]
    assert m["adjacent"] and not m["same_camera"] and m["strength"] == "strong" and m["score"] > 0.93
    assert [t["camera_id"] for t in body["trail"]] == [str(gate.id), str(lobby.id)]

    wide = await auth_client.get(f"/api/events/{seed}/appearance-matches", params={"window_minutes": 600})
    assert len(wide.json()["matches"]) == 2


async def test_switching_off_deletes_vectors_and_tells_the_boxes(auth_client, client, db_session, test_org):
    test_org.settings = {"reid_enabled": True, "retention_days": 30}
    site = await _site(db_session, test_org)
    agent, token = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, site, agent)
    await db_session.flush()
    await _ingest(client, token, cam, datetime.now(timezone.utc), _appearance(RED_JACKET))
    before = agent.assignment_version

    r = await auth_client.put("/api/settings/org/reid", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    assert (await db_session.execute(select(func.count()).select_from(PersonSighting))).scalar() == 0
    await db_session.refresh(agent)
    await db_session.refresh(test_org)
    assert agent.assignment_version == before + 1
    assert test_org.settings == {"retention_days": 30}
    assert (await auth_client.get("/api/settings/org/reid")).json()["enabled"] is False


async def test_vectors_die_with_their_event(client, db_session):
    org = await _org(db_session, "D")
    org.settings = {"reid_enabled": True}
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, await _site(db_session, org), agent)
    await db_session.flush()
    eid = await _ingest(client, token, cam, datetime.now(timezone.utc), _appearance(RED_JACKET))
    await db_session.execute(Event.__table__.delete().where(Event.id == eid))
    assert (await db_session.execute(select(func.count()).select_from(PersonSighting))).scalar() == 0
