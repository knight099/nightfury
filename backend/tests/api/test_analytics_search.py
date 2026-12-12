"""Full-text event search, the analytics endpoint and occupancy buckets."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from app.models.event import Event
from app.models.footfall_count import FootfallCount
from app.models.occupancy_count import OccupancyCount
from tests.api.test_security_fixes import _agent, _camera, _org, _site


def _event(org, cam, desc, etype="person", ts=None, feedback=None, severity="low"):
    return Event(org_id=org.id, camera_id=cam.id, site_id=cam.site_id,
                 timestamp=ts or datetime.now(timezone.utc), event_type=etype, confidence=0.9,
                 severity=severity, description=desc, bounding_boxes=[], snapshot_url="gs://s",
                 feedback=feedback)


async def test_search_is_stemmed_and_scoped(auth_client, db_session, test_org):
    site = await _site(db_session, test_org)
    cam = await _camera(db_session, test_org, site)
    other = await _org(db_session, "other-search")
    other_cam = await _camera(db_session, other, await _site(db_session, other))
    db_session.add_all([
        _event(test_org, cam, "Man walked past the loading dock carrying a ladder"),
        _event(test_org, cam, "White van parked at the gate", etype="vehicle"),
        _event(test_org, cam, "Dog near the bins", etype="animal"),
        _event(other, other_cam, "Man walking with ladder"),
    ])
    await db_session.flush()

    async def search(term):
        r = await auth_client.get("/api/events", params={"search": term})
        assert r.status_code == 200, r.text
        return sorted(e["description"] for e in r.json()["events"]), r.json()["total"]

    descs, total = await search("walking ladders")
    assert descs == ["Man walked past the loading dock carrying a ladder"] and total == 1
    assert (await search("vehicle"))[1] == 1          # event type is searchable
    assert (await search("dock OR bins"))[1] == 2
    assert (await search('"loading dock" -ladder'))[1] == 0
    assert (await search("   "))[1] == 3              # blank = no filter


async def test_search_uses_gin_index(db_session):
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = "\n".join(r[0] for r in (await db_session.execute(text(
        "EXPLAIN SELECT id FROM events WHERE search_vector @@ websearch_to_tsquery('english', 'ladder')"
    ))).all())
    assert "ix_events_search_vector" in plan


async def test_analytics(auth_client, db_session, test_org):
    test_org.timezone = "Asia/Kolkata"
    site = await _site(db_session, test_org)
    agent, _ = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, site, agent)
    # 20:30 UTC = 02:00 the next day in Kolkata.
    late = datetime.now(timezone.utc).replace(hour=20, minute=30, second=0, microsecond=0) - timedelta(days=1)
    db_session.add_all([
        _event(test_org, cam, "a", ts=late, feedback="rejected"),
        _event(test_org, cam, "b", ts=late, feedback="approved", severity="high"),
        _event(test_org, cam, "c", etype="vehicle", ts=late),
        _event(test_org, cam, "old", ts=late - timedelta(days=60)),
        FootfallCount(org_id=test_org.id, site_id=site.id, camera_id=cam.id, line_name="door",
                      bucket_at=late, count_in=5, count_out=3),
        OccupancyCount(org_id=test_org.id, site_id=site.id, camera_id=cam.id, zone_name="_frame",
                       bucket_at=late, peak=7, mean=3.5, samples=10),
    ])
    other = await _org(db_session, "other-analytics")
    other_cam = await _camera(db_session, other, await _site(db_session, other))
    db_session.add(_event(other, other_cam, "x", ts=late))
    await db_session.flush()

    r = await auth_client.get("/api/analytics", params={"days": 30})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["timezone"] == "Asia/Kolkata"
    assert body["total_events"] == 3
    assert body["by_severity"] == {"low": 2, "high": 1}
    assert {(d["event_type"], d["count"]) for d in body["by_day"]} == {("person", 2), ("vehicle", 1)}
    hours = {h["hour"]: h["count"] for h in body["by_hour"]}
    assert len(hours) == 24 and hours[2] == 3
    assert body["top_cameras"][0]["count"] == 3
    assert body["review"][0]["reviewed"] == 2 and body["review"][0]["rejected"] == 1
    assert body["footfall"][0]["count_in"] == 5
    assert body["occupancy"][0]["peak"] == 7
    assert "not exact" in body["estimate_caveat"]


async def test_heartbeat_stores_occupancy(client, db_session):
    org = await _org(db_session, "occ")
    site = await _site(db_session, org)
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, site, agent)
    r = await client.post("/internal/heartbeat", headers={"Authorization": f"Bearer {token}"}, json={
        "worker_id": "box",
        "cameras": [{"camera_id": str(cam.id), "status": "online", "occupancy": {
            "_frame": {"peak": 4, "mean": 2.25, "samples": 8},
            "Lobby": {"peak": 0, "mean": 0, "samples": 8},
            "bad": {"peak": "x"},
        }}],
    })
    assert r.status_code == 200, r.text
    rows = (await db_session.execute(select(OccupancyCount))).scalars().all()
    assert [(o.zone_name, o.peak, o.mean, o.samples) for o in rows] == [("_frame", 4, 2.25, 8)]


async def test_invite_reports_name_taken_in_another_org(auth_client, db_session):
    from app.models.user import User
    other = await _org(db_session, "taken")
    db_session.add(User(org_id=other.id, username="sameName", password_hash="x", name="x", role="owner"))
    await db_session.flush()
    # Hide the other org's user the way row-level security would.
    from unittest.mock import patch

    class _Empty:
        def scalar_one_or_none(self):
            return None

    real_execute = db_session.execute

    async def execute(stmt, *a, **kw):
        if "users.username" in str(stmt) and "INSERT" not in str(stmt):
            return _Empty()
        return await real_execute(stmt, *a, **kw)

    with patch.object(db_session, "execute", execute):
        r = await auth_client.post("/api/auth/invite", json={
            "username": "sameName", "password": "Password123!", "name": "n", "role": "viewer"})
    assert r.status_code == 400 and "taken" in r.json()["detail"]


async def test_regression_set(auth_client, db_session, test_org):
    site = await _site(db_session, test_org)
    site.timezone = "UTC"
    cam = await _camera(db_session, test_org, site)
    other = await _org(db_session, "other-regress")
    other_cam = await _camera(db_session, other, await _site(db_session, other))
    day = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    night = day.replace(hour=2)
    ok = _event(test_org, cam, "ok", ts=day, feedback="approved")
    ok.bounding_boxes = [{"x1": 1, "y1": 2, "x2": 30, "y2": 40, "label": "person"}, {"bad": 1}]
    gemini_wrong = _event(test_org, cam, "gw", ts=day, feedback="approved")
    gemini_wrong.verification = "rejected"
    fa = _event(test_org, cam, "fa", ts=night, feedback="rejected")
    rc = _event(test_org, cam, "rc", ts=night, feedback="reclassified", etype="person")
    rc.feedback_label = "animal"
    db_session.add_all([ok, gemini_wrong, fa, rc,
                        _event(test_org, cam, "unlabelled", ts=day),
                        _event(other, other_cam, "theirs", ts=day, feedback="rejected")])
    await db_session.flush()

    r = await auth_client.get("/api/events/regression-set")
    assert r.status_code == 200, r.text
    items = {i["event_id"]: i for i in r.json()["items"]}
    assert r.json()["count"] == 4 and set(items) == {str(e.id) for e in (ok, gemini_wrong, fa, rc)}
    assert items[str(ok.id)]["truth"] == ["person"] and not items[str(ok.id)]["hard"]
    assert items[str(ok.id)]["rois"] == [[1, 2, 30, 40]]
    assert items[str(ok.id)]["lighting"] == "day" and items[str(fa.id)]["lighting"] == "night"
    assert items[str(fa.id)]["truth"] == [] and items[str(rc.id)]["truth"] == ["animal"]
    assert items[str(gemini_wrong.id)]["hard"]

    hard = await auth_client.get("/api/events/regression-set", params={"hard_only": "true"})
    assert {i["event_id"] for i in hard.json()["items"]} == {str(e.id) for e in (gemini_wrong, fa, rc)}
