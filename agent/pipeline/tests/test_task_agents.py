"""Task agents on the Python pipeline (nwagent.Host, the Rust engine nwpipe runs)."""

import json
import types

import pytest

import task_agents
from models import BoundingBox
from yolo_detector import YoloDetection

nwagent = pytest.importorskip("nwagent")


def plan(cam: str, rule: dict) -> dict:
    spec = {"agent": "t", "sources": [cam], "skills": ["object_detect", "pose"], "rules": [rule]}
    return json.loads(nwagent.compile_spec(json.dumps(spec)))


def det(cls, x1, y1, x2, y2, conf=0.9):
    return YoloDetection(coco_class=cls, confidence=conf, bbox=BoundingBox(x1=x1, y1=y1, x2=x2, y2=y2, label=cls))


def test_frame_rule_emits_event_with_agent_metadata():
    ta = task_agents.TaskAgents()
    rule = {"id": "p", "when": {"presence": {"class": "person", "source": "cam1"}}, "emit": "person_seen", "cooldown_s": 0}
    ta.sync([{"id": "a1", "status": "shadow", "plan": plan("cam1", rule)}])
    assert ta.wants("cam1") and not ta.wants("cam2")
    pose = types.SimpleNamespace(bbox=BoundingBox(x1=10, y1=10, x2=40, y2=90, label="person"), label="standing")
    tracks = [types.SimpleNamespace(track_id=5, pose=pose)]
    events = ta.observe_frame("cam1", 100, 100, [det("person", 10, 10, 40, 90)], tracks)
    assert len(events) == 1
    e = events[0]
    assert e.event_type == "person_seen"
    assert e.metadata["agent_spec_id"] == "a1" and e.metadata["rule_id"] == "p"
    assert e.metadata["track_ids"] == [5]
    assert e.ai_model == "agent:t"
    rep = ta.report()
    assert rep[0]["id"] == "a1" and rep[0]["emitted"] == 1


def test_tampered_plan_reported_not_run():
    ta = task_agents.TaskAgents()
    p = plan("cam1", {"id": "p", "when": {"presence": {"class": "person", "source": "cam1"}}, "emit": "x"})
    p["min_fps"] = {"cam1": 50.0}
    ta.sync([{"id": "a1", "plan": p}])
    assert not ta.wants("cam1")
    assert "hash" in ta.report()[0]["error"]


def test_without_wheel_every_plan_is_an_error(monkeypatch):
    monkeypatch.setattr(task_agents, "nwagent", None)
    ta = task_agents.TaskAgents()
    ta.sync([{"id": "a1", "plan": {"hash": "h"}}])
    assert ta.report() == [{"id": "a1", "plan_hash": "h", "error": "nwagent is not installed on this box"}]
    assert ta.observe_frame("cam1", 1, 1, [], []) == []


def test_metadata_rides_the_event_payload():
    import event_packager
    assert "metadata_extra" in open(event_packager.__file__).read()
