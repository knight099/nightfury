"""Demand scheduler, escalation broker and segment recorder on the Python pipeline."""

import asyncio
import json
from pathlib import Path

import numpy as np
import pytest

import escalation_broker as eb
import segment_recorder as sr
import task_agents

nwagent = pytest.importorskip("nwagent")


def test_buckets_cache_and_parse():
    b = eb.TokenBucket(2.0, 0.0)
    assert b.take(0.0) and b.take(0.0) and not b.take(0.0)
    assert b.take(30.0)
    br = eb.Broker(per_minute=4.0, cache_seconds=60.0)
    k = eb.cache_key("a", "r", "c", [2, 1])
    assert k == eb.cache_key("a", "r", "c", [1, 2])
    assert br.gate(k, "a", 0.0) == "ask"
    assert br.gate("other", "a", 0.0) == "throttled"  # per-agent 1/min
    assert br.gate("x", "b", 0.0) == "ask"
    br.remember(k, eb.Verdict("no", "nobody there"), 1.0)
    v = br.gate(k, "a", 2.0)
    assert isinstance(v, eb.Verdict) and v.cached and v.rejects
    assert eb.parse_verdict('```json\n{"answer": "YES", "reason": "a forklift"}\n```') == ("yes", "a forklift")
    assert eb.parse_verdict('{"answer": "maybe"}')[0] == "unsure"
    assert eb.parse_verdict("nothing")[0] == "unsure"
    assert "Image 1" in eb.prompt("helmet?", "ppe", "r", 1)


def test_grid_and_padding():
    f = np.full((20, 40, 3), 200, dtype=np.uint8)
    assert eb.grid(f, []) is None
    g = eb.grid(f, [(0, 0, 10, 20), (10, 0, 40, 10), (0, 0, 5, 5)], cell=16)
    assert g.shape == (32, 32, 3)
    assert eb.padded((10, 10, 20, 20), 40, 20) == (8, 8, 22, 20)


def test_broker_verify_uses_cascade_and_meters():
    class Usage:
        rows = []

        def record(self, *a):
            self.rows.append(a)

    class Router:
        usage = Usage()

        async def generate_text_with_images(self, prompt, images, usage_out=None):
            assert len(images) == 2  # grid + whole frame
            usage_out.update({"model": "gemini-2.5-flash", "input_tokens": 100, "output_tokens": 5})
            return '{"answer": "no", "reason": "no person"}'

    br = eb.Broker(per_minute=60.0, cache_seconds=60.0)
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    em = {"agent": "t", "rule_id": "r", "track_ids": [3]}
    v = asyncio.run(br.verify(Router(), "cam", "a1", em, "anyone?", frame, [(10, 10, 50, 90)]))
    assert v.rejects and v.provider == "gemini"
    assert Router.usage.rows[0][:3] == ("cam", "gemini", "gemini-2.5-flash")
    again = asyncio.run(br.verify(Router(), "cam", "a1", em, "anyone?", frame, [(10, 10, 50, 90)]))
    assert again.cached


def test_recorder_helpers(tmp_path: Path):
    for n in ("100.ts", "110.ts", "120.ts", "x.txt", "abc.ts"):
        (tmp_path / n).write_bytes(b"abc")
    segs = sr.list_segments(tmp_path)
    assert [s[0] for s in segs] == [100, 110, 120]
    assert [s[0] for s in sr.covering(segs, 108, 115, 10)] == [100, 110]
    sized = [(s, p, 10) for s, p in segs]
    assert [p.name for p in sr.prune_plan(sized, 200, 95, 1000)] == ["100.ts"]
    assert len(sr.prune_plan(sized, 120, 1000, 15)) == 2
    a = sr.record_args("rtsp://u:p@cam/1", tmp_path, 10)
    assert "copy" in a and a[-1].endswith("%s.ts")
    r = sr.Recorder(str(tmp_path), "../evil/cam", seg=1)
    assert r.dir.name == "evilcam" and r.segment_seconds == 2


def test_demand_and_plate_watchlist_through_host():
    spec = {"agent": "gate", "sources": ["cam1"], "rules": [
        {"id": "w", "when": {"plate": {"list": ["KA01AB1234"]}}, "emit": "watchlist", "record": {"pre_s": 10, "post_s": 10}},
        {"id": "f", "when": {"presence": {"class": "forklift"}}, "emit": "forklift"}]}
    plan = json.loads(nwagent.compile_spec(json.dumps(spec)))
    ta = task_agents.TaskAgents()
    ta.sync([{"id": "g", "plan": plan}])
    d = ta.demand("cam1")
    assert {"plate_ocr", "open_vocab", "track", "object_detect"} <= set(d["skills"])
    assert d["open_classes"] == ["forklift"] and d["record_s"] == 20 and d["min_fps"] == 2
    events, seen = ta.observe_full("cam1", 100, 100, [("car", 0.8, (0.0, 0.0, 50.0, 50.0))], [],
                                   [(9, (0.0, 0.0, 50.0, 50.0))], ["ka-01 ab 1234"], {})
    assert len(events) == 1
    assert events[0]["emission"]["texts"] == ["KA01AB1234"]
    assert seen[0]["track_id"] == 9 and seen[0]["text"] == "ka-01 ab 1234"
    ev = task_agents.to_event(events[0])
    assert ev.metadata["texts"] == ["KA01AB1234"] and ev.description.endswith("KA01AB1234")
    report = ta.report()[0]
    assert "plate_ocr" in report["skills"]
