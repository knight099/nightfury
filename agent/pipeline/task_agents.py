"""Task agents on the Python pipeline: the shared Rust host (`nwagent.Host`).

The backend places compiled agent plans on this box (`agents` in the
assignments answer). Each runs in the same Rust engine nwpipe uses. Without
the `nwagent` wheel the pipeline runs as before and reports every placed
plan as an error, so the dashboard says why the agent is not running.
"""

from __future__ import annotations

import json
import logging
import time

from models import BoundingBox, DetectedEvent

logger = logging.getLogger(__name__)

try:  # pragma: no cover - depends on the wheel
    import nwagent  # type: ignore
except ImportError:  # pragma: no cover
    nwagent = None


class TaskAgents:
    def __init__(self) -> None:
        self.host = nwagent.Host() if nwagent is not None else None
        self._missing: list[dict] = []

    @property
    def available(self) -> bool:
        return self.host is not None

    def sync(self, plans: list[dict]) -> None:
        if self.host is None:
            self._missing = [
                {"id": p.get("id"), "plan_hash": (p.get("plan") or {}).get("hash"), "error": "nwagent is not installed on this box"}
                for p in plans if p.get("id")
            ]
            return
        started, stopped = self.host.sync(json.dumps(plans))
        for i in started:
            logger.info(f"Task agent {i} started")
        for i in stopped:
            logger.info(f"Task agent {i} stopped")

    def wants(self, camera_id: str) -> bool:
        return self.host is not None and self.host.wants(camera_id)

    def demand(self, camera_id: str) -> dict:
        """What the running agents need from this camera (skills, classes,
        prompts, min_fps, record_s); empty when none."""
        if self.host is None:
            return {"skills": [], "classes": [], "prompts": [], "min_fps": 0.0, "record_s": 0.0, "open_classes": []}
        return json.loads(self.host.demand(camera_id))

    def observe_full(self, camera_id: str, width: int, height: int, dets, tracks, objects, texts, scene):
        """dets: [(class, conf, (x1, y1, x2, y2))]; returns (raw events, detections as seen by the engine)."""
        if self.host is None:
            return [], []
        out = json.loads(self.host.observe_frame_full(camera_id, int(time.time() * 1000), width, height,
                                                      dets, tracks, objects, texts, scene))
        return out["events"], out["detections"] or []

    def observe_frame(self, camera_id: str, width: int, height: int, detections, tracks) -> list[DetectedEvent]:
        """detections: YoloDetection list; tracks: PersonTracker tracks (may be empty)."""
        if self.host is None:
            return []
        dets = [(d.coco_class, float(d.confidence), (d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2)) for d in detections]
        trk = [
            (int(t.track_id), (t.pose.bbox.x1, t.pose.bbox.y1, t.pose.bbox.x2, t.pose.bbox.y2), str(t.pose.label))
            for t in tracks
        ]
        out = self.host.observe_frame(camera_id, int(time.time() * 1000), width, height, dets, trk)
        return to_events(out)

    def tick(self, cameras: list[str]) -> None:
        if self.host is None or self.host.is_empty():
            return
        for agent_id, rule in self.host.tick(int(time.time() * 1000), cameras):
            logger.warning(f"Task agent {agent_id}: rule {rule} fired but none of its cameras runs here")

    def sources(self) -> list[str]:
        return list(self.host.sources()) if self.host is not None else []

    def observe_input(self, observation: dict, cameras: list[str]) -> None:
        """A microphone / sensor observation; its events wait for a camera of the agent."""
        if self.host is None:
            return
        for agent_id, rule in self.host.observe_input(json.dumps(observation), cameras):
            logger.warning(f"Task agent {agent_id}: rule {rule} fired on {observation.get('source')} but none of its cameras runs here")

    def take_pending(self, camera_id: str) -> list[dict]:
        """Raw events (emission + metadata) queued by the tick for this camera."""
        if self.host is None:
            return []
        return json.loads(self.host.take_pending(camera_id))

    def report(self) -> list[dict]:
        if self.host is None:
            return list(self._missing)
        return json.loads(self.host.report())


def to_event(item: dict, boxes: list[BoundingBox] | None = None) -> DetectedEvent:
    e = item["emission"]
    return DetectedEvent(
        event_type=e["event_type"],
        confidence=float(e["confidence"]),
        severity=e["severity"],
        description=item["description"],
        bounding_boxes=boxes or [],
        ai_model=f"agent:{e['agent']}",
        metadata=dict(item["metadata"]),
    )


def to_events(raw) -> list[DetectedEvent]:
    return [to_event(item) for item in (json.loads(raw) if isinstance(raw, str) else raw)]


class ObjectTracker:
    """Every-class tracker for agents that need tracks (Rust ByteTrack when
    nwframe is installed, the vendored one otherwise)."""

    def __init__(self) -> None:
        from nwaccel import rust
        nw = rust()
        self._rust = nw.Tracker(frame_rate=5, smooth_length=3) if nw is not None else None
        if self._rust is None:
            from sv_vendor import ByteTrack
            self._bt = ByteTrack(frame_rate=5)

    def update(self, boxes: list[tuple[float, float, float, float]]) -> list[tuple[int, tuple[float, float, float, float]]]:
        import numpy as np
        xyxy = np.array(boxes, dtype=np.float64).reshape(-1, 4)
        if self._rust is not None:
            out, _, ids = self._rust.update(xyxy, np.ones(len(boxes)), smooth=bool(boxes))
            return [(int(i), tuple(float(v) for v in b)) for b, i in zip(out, ids)]
        from sv_vendor import Detections
        if not boxes:
            self._bt.update_with_detections(Detections.empty())
            return []
        det = Detections(xyxy=xyxy.astype(np.float32), confidence=np.ones(len(boxes), dtype=np.float32),
                         class_id=np.zeros(len(boxes), dtype=int))
        t = self._bt.update_with_detections(det)
        return [(int(i), tuple(float(v) for v in b)) for b, i in zip(t.xyxy, t.tracker_id)]


_shared: TaskAgents | None = None


def shared_agents() -> TaskAgents:
    global _shared
    if _shared is None:
        _shared = TaskAgents()
    return _shared


__all__ = ["TaskAgents", "shared_agents", "to_events", "BoundingBox"]
