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

    def take_pending(self, camera_id: str) -> list[DetectedEvent]:
        if self.host is None:
            return []
        return to_events(self.host.take_pending(camera_id))

    def report(self) -> list[dict]:
        if self.host is None:
            return list(self._missing)
        return json.loads(self.host.report())


def to_events(raw: str) -> list[DetectedEvent]:
    events = []
    for item in json.loads(raw):
        e = item["emission"]
        events.append(
            DetectedEvent(
                event_type=e["event_type"],
                confidence=float(e["confidence"]),
                severity=e["severity"],
                description=item["description"],
                bounding_boxes=[],
                ai_model=f"agent:{e['agent']}",
                metadata=item["metadata"],
            )
        )
    return events


_shared: TaskAgents | None = None


def shared_agents() -> TaskAgents:
    global _shared
    if _shared is None:
        _shared = TaskAgents()
    return _shared


__all__ = ["TaskAgents", "shared_agents", "to_events", "BoundingBox"]
