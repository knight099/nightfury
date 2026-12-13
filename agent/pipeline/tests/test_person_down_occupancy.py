"""Person-down heuristic, occupancy counts and crowd alerts."""
from types import SimpleNamespace

import pytest

from models import BoundingBox, CameraConfig
from occupancy import FRAME, OccupancyCounter
from person_down import PersonDownMonitor, is_lying
from pose_detector import KP, PersonPose
from yolo_detector import decide


def _pose(x1, y1, x2, y2, shoulders, hips, conf=0.9):
    kps = [(0.0, 0.0, 0.0)] * 17
    kps = list(kps)
    kps[KP["left_shoulder"]] = (*shoulders, conf)
    kps[KP["right_shoulder"]] = (*shoulders, conf)
    kps[KP["left_hip"]] = (*hips, conf)
    kps[KP["right_hip"]] = (*hips, conf)
    return PersonPose(bbox=BoundingBox(x1, y1, x2, y2, "person"), keypoints=kps)


LYING = _pose(100, 400, 300, 470, shoulders=(120, 430), hips=(220, 440))
STANDING = _pose(100, 200, 160, 400, shoulders=(130, 230), hips=(130, 300))
CROUCHED_WIDE = _pose(100, 300, 260, 400, shoulders=(150, 310), hips=(160, 380))  # wide box, upright torso


def test_is_lying():
    assert is_lying(LYING)
    assert not is_lying(STANDING)
    assert not is_lying(CROUCHED_WIDE)
    no_torso = _pose(100, 400, 300, 450, shoulders=(0, 0), hips=(0, 0), conf=0.0)
    assert is_lying(no_torso)        # 4:1 box with no keypoints
    no_torso.bbox = BoundingBox(100, 400, 220, 470, "person")
    assert not is_lying(no_torso)    # 1.7:1 is not enough without a torso


def _track(tid, pose):
    return SimpleNamespace(track_id=tid, pose=pose)


def test_person_down_fires_once_after_hold_and_rearms():
    m = PersonDownMonitor(hold_seconds=10, min_samples=3)
    assert m.update([_track(1, LYING)], 0) == []
    assert m.update([_track(1, LYING)], 5) == []
    events = m.update([_track(1, LYING)], 11)
    assert [e.event_type for e in events] == ["person_down"]
    assert events[0].severity == "high" and events[0].ai_model == "yolo26n-pose"
    assert m.update([_track(1, LYING)], 30) == []          # once per spell
    m.update([_track(1, STANDING)], 31)                     # gets up: re-arm
    for t in (32, 38, 43):
        out = m.update([_track(1, LYING)], t)
    assert len(out) == 1


def test_person_down_needs_continuous_lying():
    m = PersonDownMonitor(hold_seconds=10, min_samples=3)
    m.update([_track(1, LYING)], 0)
    m.update([_track(1, STANDING)], 6)
    m.update([_track(1, LYING)], 8)
    assert m.update([_track(1, LYING)], 12) == []           # only 4s since lying again


def _box(cx, cy):
    return BoundingBox(cx - 10, cy - 20, cx + 10, cy + 20, "person")


ZONE = {"name": "Queue", "points": [[0, 0], [100, 0], [100, 100], [0, 100]], "max_people": 2}


def _cam(events, zones=None):
    return CameraConfig(camera_id="c", org_id="o", name="n", ingest_mode="rtsp_pull",
                        enabled_events=events, detection_zones=zones or [ZONE])


def test_occupancy_only_when_enabled():
    assert OccupancyCounter.for_camera(_cam(["person"])) is None
    counter = OccupancyCounter.for_camera(_cam(["occupancy_count"]))
    assert counter.update([_box(50, 50)] * 3 + [_box(500, 500)], 0) == []   # no alerts without crowd_spike
    counter.update([_box(50, 50)], 1)
    out = counter.drain()
    assert out[FRAME] == {"peak": 4, "mean": 2.5, "samples": 2}
    assert out["Queue"] == {"peak": 3, "mean": 2.0, "samples": 2}
    assert counter.drain() == {}


def test_crowd_alert_needs_two_samples_and_cools_down():
    counter = OccupancyCounter.for_camera(_cam(["crowd_spike"]))
    crowd = [_box(50, 50)] * 3
    assert counter.update(crowd, 0) == []
    events = counter.update(crowd, 1)
    assert [e.event_type for e in events] == ["crowd_spike"] and events[0].zone == "Queue"
    assert counter.update(crowd, 2) == []        # cooldown
    assert counter.update(crowd, 400) != []      # after cooldown


def test_edge_only_types_do_not_force_gemini():
    cfg = _cam(["person", "person_down", "crowd_spike"])
    assert decide([], cfg, 0.75, 0.35).action == "drop"


def test_fractional_zones_are_scaled_to_pixels():
    from models import scale_zones
    zones = [{"name": "door", "points": [[0.5, 0.5], [1, 0.5], [1, 1]], "max_people": 3},
             {"name": "px", "points": [[10, 10], [200, 10], [200, 200]]}]
    out = scale_zones(zones, 1280, 720)
    assert out[0]["points"] == [[640, 360], [1280, 360], [1280, 720]] and out[0]["max_people"] == 3
    assert out[1]["points"] == zones[1]["points"]


def test_intrusion_matches_editor_drawn_zone():
    from models import scale_zones
    from yolo_detector import YoloDetection
    cfg = _cam(["intrusion"], zones=[{"name": "yard", "points": [[0, 0], [0.5, 0], [0.5, 1], [0, 1]]}])
    det = YoloDetection(coco_class="person", confidence=0.9, bbox=BoundingBox(100, 300, 160, 420, "person"))
    # Raw fractions: the Python zone check crashed, the Rust one matches nothing.
    from nwaccel import rust
    if rust() is None:
        with pytest.raises(IndexError):
            decide([det], cfg, 0.75, 0.35)
    else:
        raw = decide([det], cfg, 0.75, 0.35)
        assert all(e.event_type != "intrusion" for e in raw.events)
    import dataclasses
    px = dataclasses.replace(cfg, detection_zones=scale_zones(cfg.detection_zones, 1280, 720))
    d = decide([det], px, 0.75, 0.35)
    assert d.action == "emit" and d.events[0].event_type == "intrusion"
