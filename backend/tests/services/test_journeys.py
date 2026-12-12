"""Journeys across the camera map: any route, from any event on it."""
import itertools
import math
from datetime import datetime, timedelta, timezone

import pytest

from app.models.camera_connection import CameraConnection
from app.models.event import Event
from app.models.person_sighting import PersonSighting
from app.services.journeys import build_journey, normalise_pair
from tests.api.test_security_fixes import _camera, _org, _site

T0 = datetime(2026, 12, 12, 2, 0, tzinfo=timezone.utc)


async def _map(db, org, edges, n):
    """Cameras "1".."n" at one site, joined by ``edges`` (1-based pairs)."""
    site = await _site(db, org)
    cams = [await _camera(db, org, site) for _ in range(n)]
    for a, b in edges:
        x, y = normalise_pair(cams[a - 1].id, cams[b - 1].id)
        db.add(CameraConnection(org_id=org.id, site_id=site.id, camera_a_id=x, camera_b_id=y, label=f"{a}-{b}"))
    await db.flush()
    return cams, {c.id: str(i + 1) for i, c in enumerate(cams)}


def _ev(org, cam, minutes, etype="person", boxes=None):
    return Event(org_id=org.id, camera_id=cam.id, site_id=cam.site_id, timestamp=T0 + timedelta(minutes=minutes),
                 event_type=etype, confidence=0.9, severity="low", description=etype,
                 bounding_boxes=boxes or [], snapshot_url="gs://x")


async def _walk(db, org, cams, route, gap=2, etype="person"):
    events = [_ev(org, cams[c - 1], i * gap, etype) for i, c in enumerate(route)]
    db.add_all(events)
    await db.flush()
    return events


async def _path(db, seed, names, **kw):
    j = await build_journey(db, seed, **kw)
    return "".join(names[s.camera_id] for s in j.steps), j


@pytest.mark.parametrize("route", list(itertools.permutations([1, 2, 3])))
async def test_every_order_through_three_connected_cameras(db_session, route):
    org = await _org(db_session, "perm")
    cams, names = await _map(db_session, org, [(1, 2), (1, 3), (2, 3)], 3)
    events = await _walk(db_session, org, cams, route)
    want = "".join(map(str, route))
    for seed in events:  # opened from the first, middle or last camera
        got, j = await _path(db_session, seed, names)
        assert got == want, (route, names[seed.camera_id], got)
        assert [s.is_seed for s in j.steps] == [e.id == seed.id for e in events]


async def test_route_follows_the_drawn_map(db_session):
    """Map 1 - 3 - 2 (no door between 1 and 2)."""
    org = await _org(db_session, "line")
    cams, names = await _map(db_session, org, [(1, 3), (3, 2)], 3)
    events = await _walk(db_session, org, cams, [1, 3, 2])
    got, j = await _path(db_session, events[1], names)
    assert got == "132"
    assert [s.via for s in j.steps] == [None, "1-3", "3-2"]
    assert "3 sightings on 3 connected cameras over 4 min: " in j.summary
    assert "may or may not be the same person" in j.summary


async def test_unconnected_cameras_are_not_linked(db_session):
    org = await _org(db_session, "gap")
    cams, names = await _map(db_session, org, [(1, 3), (3, 2)], 3)
    events = await _walk(db_session, org, cams, [1, 2])  # 1 -> 2 has no connection
    assert (await _path(db_session, events[0], names))[0] == "1"


async def test_other_kinds_of_event_do_not_hijack_the_path(db_session):
    org = await _org(db_session, "kinds")
    cams, names = await _map(db_session, org, [(1, 2), (1, 3), (2, 3)], 3)
    p1, p3, p2 = _ev(org, cams[0], 0), _ev(org, cams[2], 2), _ev(org, cams[1], 4)
    dog = _ev(org, cams[1], 1, "animal")
    van = _ev(org, cams[1], 1.5, "vehicle")
    loiter = _ev(org, cams[1], 4, "loitering")  # person-like, but 2 already has p2 later
    db_session.add_all([p1, p3, p2, dog, van])
    await db_session.flush()
    assert (await _path(db_session, p1, names))[0] == "132"
    # A vehicle's path only follows vehicles.
    v2 = _ev(org, cams[2], 3, "vehicle")
    db_session.add_all([v2, loiter])
    await db_session.flush()
    assert (await _path(db_session, van, names))[0] == "23"


async def test_coming_back_is_a_return_standing_in_the_overlap_is_not(db_session):
    org = await _org(db_session, "back")
    cams, names = await _map(db_session, org, [(1, 2), (2, 3)], 3)
    events = await _walk(db_session, org, cams, [1, 2, 3, 2, 1])
    assert (await _path(db_session, events[2], names))[0] == "12321"

    org2 = await _org(db_session, "overlap")
    cams2, names2 = await _map(db_session, org2, [(1, 2)], 2)
    flicker = [_ev(org2, cams2[i % 2], i * 0.1) for i in range(8)]  # 6 s apart, both views
    db_session.add_all(flicker)
    await db_session.flush()
    assert (await _path(db_session, flicker[0], names2))[0] == "12"


async def test_gap_longer_than_the_window_ends_the_path(db_session):
    org = await _org(db_session, "slow")
    cams, names = await _map(db_session, org, [(1, 2), (2, 3)], 3)
    events = [_ev(org, cams[0], 0), _ev(org, cams[1], 3), _ev(org, cams[2], 30)]
    db_session.add_all(events)
    await db_session.flush()
    assert (await _path(db_session, events[0], names))[0] == "12"
    assert (await _path(db_session, events[0], names, window=timedelta(minutes=30)))[0] == "123"


async def test_max_chain_bounds_the_whole_path(db_session):
    org = await _org(db_session, "long")
    cams, names = await _map(db_session, org, [(i, i + 1) for i in range(1, 6)], 6)
    events = await _walk(db_session, org, cams, [1, 2, 3, 4, 5, 6])
    got, j = await _path(db_session, events[2], names, max_chain=4)
    assert len(j.steps) == 4 and "3" in got and got in "123456"


def _unit(*hot, dims=16):
    v = [0.02] * dims
    for i in hot:
        v[i] = 1.0
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


RED, BLUE = _unit(0, 1), _unit(7, 8)


async def test_two_people_crossing_are_kept_apart_by_appearance(db_session):
    """Red goes 1 -> 2, blue goes 1 -> 3; blue reaches 3 first."""
    org = await _org(db_session, "two")
    cams, names = await _map(db_session, org, [(1, 2), (1, 3), (2, 3)], 3)
    red1, blue1 = _ev(org, cams[0], 0), _ev(org, cams[0], 0.5)
    blue3, red2 = _ev(org, cams[2], 1), _ev(org, cams[1], 2)
    db_session.add_all([red1, blue1, blue3, red2])
    await db_session.flush()

    # Without appearance, timing alone picks the closer event: the wrong person.
    assert (await _path(db_session, red1, names))[0] == "132"

    for e, v in ((red1, RED), (blue1, BLUE), (blue3, BLUE), (red2, RED)):
        db_session.add(PersonSighting(org_id=org.id, site_id=e.site_id, camera_id=e.camera_id, event_id=e.id,
                                      timestamp=e.timestamp, bbox=[0, 0, 10, 30], model="stripes-v1", embedding=v))
    await db_session.flush()
    got, j = await _path(db_session, red1, names)
    assert got == "12"
    assert j.steps[1].appearance_score > 0.99
    assert "clothing similarity" in j.summary
    assert (await _path(db_session, blue3, names))[0] == "13"


async def test_journey_api(auth_client, db_session, test_org):
    cams, names = await _map(db_session, test_org, [(1, 3), (3, 2)], 3)
    events = await _walk(db_session, test_org, cams, [1, 3, 2])
    r = await auth_client.get(f"/api/events/{events[2].id}/journey")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_journey"] is True
    assert [names[__import__("uuid").UUID(s["camera_id"])] for s in body["steps"]] == ["1", "3", "2"]
    assert [s["is_seed"] for s in body["steps"]] == [False, False, True]
    assert body["steps"][0]["appearance_score"] is None

    other = await _org(db_session, "nope")
    ocams, _ = await _map(db_session, other, [(1, 2)], 2)
    theirs = await _walk(db_session, other, ocams, [1, 2])
    assert (await auth_client.get(f"/api/events/{theirs[0].id}/journey")).status_code == 404


async def test_assistant_trace_journey_tool(db_session, test_org, test_user):
    import json
    import uuid as _uuid

    from app.services.assistant import registry
    import app.services.assistant.tools.read  # noqa: F401  (registers tools)

    cams, names = await _map(db_session, test_org, [(1, 3), (3, 2)], 3)
    events = await _walk(db_session, test_org, cams, [1, 3, 2])
    ctx = registry.ToolContext(db_session, test_user, test_org.id, _uuid.uuid4())
    out = await registry.dispatch("trace_journey", {"event_id": str(events[1].id)}, ctx)
    json.dumps(out)
    assert out["has_journey"] is True
    assert [names[_uuid.UUID(s["camera_id"])] for s in out["steps"]] == ["1", "3", "2"]
    assert [s["is_this_event"] for s in out["steps"]] == [False, True, False]
    assert "may or may not be the same person" in out["caveat"]

    other = await _org(db_session, "theirs")
    ocams, _ = await _map(db_session, other, [(1, 2)], 2)
    theirs = await _walk(db_session, other, ocams, [1, 2])
    assert (await registry.dispatch("trace_journey", {"event_id": str(theirs[0].id)}, ctx)) == {"error": "event not found"}


async def test_a_better_match_further_on_does_not_skip_the_camera_between(db_session):
    """Found live: same person on 1, 3, 2; camera 2 scores higher than 3, so
    picking the best score jumped 1 -> 2 and dropped 3."""
    org = await _org(db_session, "skip")
    cams, names = await _map(db_session, org, [(1, 2), (1, 3), (2, 3)], 3)
    events = await _walk(db_session, org, cams, [1, 3, 2])
    near = [x + (0.3 if i == 2 else 0) for i, x in enumerate(RED)]  # still red, ~0.96 on camera 3
    near = [x / math.sqrt(sum(y * y for y in near)) for x in near]
    for e, v in zip(events, (RED, near, RED)):
        db_session.add(PersonSighting(org_id=org.id, site_id=e.site_id, camera_id=e.camera_id, event_id=e.id,
                                      timestamp=e.timestamp, bbox=[0, 0, 10, 30], model="stripes-v1", embedding=v))
    await db_session.flush()
    for seed in events:
        assert (await _path(db_session, seed, names))[0] == "132"


def _toward(base, other, w):
    v = [(1 - w) * x + w * y for x, y in zip(base, other)]
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v]


async def test_same_person_turned_round_stays_on_the_path(db_session):
    """Real footage: one person on two cameras often scores well under the
    match threshold (about 0.7-0.85 with stripes-v2). Only a clearly
    different person (below rule_out) may break the path."""
    from app.services.reid import thresholds

    org = await _org(db_session, "turn")
    cams, names = await _map(db_session, org, [(1, 2), (2, 3)], 3)
    events = await _walk(db_session, org, cams, [1, 2, 3])
    for e, v in zip(events, (RED, _toward(RED, BLUE, 0.45), _unit(12, 13))):
        db_session.add(PersonSighting(org_id=org.id, site_id=e.site_id, camera_id=e.camera_id, event_id=e.id,
                                      timestamp=e.timestamp, bbox=[0, 0, 10, 30], model="stripes-v2", embedding=v))
    await db_session.flush()
    got, j = await _path(db_session, events[0], names)
    s12 = j.steps[1].appearance_score
    assert thresholds("stripes-v2").rule_out < s12 < thresholds("stripes-v2").min_score
    # 1 -> 2 kept although under the match threshold; 2 -> 3 is someone else.
    assert got == "12"


def test_thresholds_are_per_descriptor():
    from app.services.reid import strength, thresholds

    s, o = thresholds("stripes-v2"), thresholds("onnx:youtu.onnx")
    assert o.min_score < s.min_score and o.rule_out <= o.min_score <= o.strong
    assert strength(0.75, "onnx:youtu.onnx") == "strong"
    assert strength(0.75, "stripes-v2") == "possible"
    assert thresholds("stripes-v1").min_score == 0.88  # boxes not yet upgraded
