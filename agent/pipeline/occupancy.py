"""People counts per detection zone, and a crowd alert when a zone is over
its operator-set limit.

Counts come from the YOLO person detections the gate already makes, so they
cost no extra inference. Zone membership uses the box centre, the same test
intrusion uses. An ESTIMATE: people overlapping in a crowd merge into one box,
so dense scenes read low, exactly when a crowd limit matters most; set limits
with headroom. Only sampled frames are counted.

Turned on per camera by enabling ``occupancy_count`` (counts only) or
``crowd_spike`` (counts plus an alert for any zone with ``max_people``).
"""
import time
from dataclasses import dataclass, field

from models import BoundingBox, DetectedEvent
from yolo_detector import point_in_polygon

FRAME = "_frame"
OCCUPANCY_EVENT_TYPES = {"occupancy_count", "crowd_spike"}
CROWD_CONSECUTIVE_SAMPLES = 2
CROWD_COOLDOWN_SECONDS = 300.0


@dataclass
class _Bucket:
    peak: int = 0
    total: int = 0
    samples: int = 0


@dataclass
class _Crowd:
    over: int = 0
    last_alert: float = field(default=-1e18)


class OccupancyCounter:
    def __init__(self, zones: list[dict], alerts: bool):
        self.zones = [z for z in zones or [] if len(z.get("points", [])) >= 3]
        self.alerts = alerts
        self._buckets: dict[str, _Bucket] = {}
        self._crowd: dict[str, _Crowd] = {}

    @classmethod
    def for_camera(cls, camera_config) -> "OccupancyCounter | None":
        enabled = set(camera_config.enabled_events)
        if not enabled & OCCUPANCY_EVENT_TYPES:
            return None
        return cls(camera_config.detection_zones, alerts="crowd_spike" in enabled)

    def _add(self, name: str, n: int) -> None:
        b = self._buckets.setdefault(name, _Bucket())
        b.peak = max(b.peak, n)
        b.total += n
        b.samples += 1

    def update(self, person_boxes: list, now: float | None = None,
               zones: list[dict] | None = None) -> list[DetectedEvent]:
        """``zones``: the same zones in frame pixels, when they were saved as fractions."""
        now = time.time() if now is None else now
        self._add(FRAME, len(person_boxes))
        events = []
        for z in (self.zones if zones is None else [z for z in zones if len(z.get("points", [])) >= 3]):
            name = str(z.get("name") or "zone")
            inside = [
                b for b in person_boxes
                if point_in_polygon((b.x1 + b.x2) / 2, (b.y1 + b.y2) / 2, z["points"])
            ]
            self._add(name, len(inside))
            limit = z.get("max_people")
            if not self.alerts or not isinstance(limit, (int, float)) or limit <= 0:
                continue
            c = self._crowd.setdefault(name, _Crowd())
            c.over = c.over + 1 if len(inside) > limit else 0
            if c.over >= CROWD_CONSECUTIVE_SAMPLES and now - c.last_alert >= CROWD_COOLDOWN_SECONDS:
                c.last_alert = now
                events.append(DetectedEvent(
                    event_type="crowd_spike",
                    confidence=0.8,
                    severity="medium",
                    description=f"About {len(inside)} people in {name} (limit {int(limit)}; estimate)",
                    bounding_boxes=[BoundingBox(x1=b.x1, y1=b.y1, x2=b.x2, y2=b.y2, label="person") for b in inside],
                    zone=name,
                    ai_model="yolo26n",
                ))
        return events

    def drain(self) -> dict[str, dict]:
        out = {
            name: {"peak": b.peak, "mean": round(b.total / b.samples, 3), "samples": b.samples}
            for name, b in self._buckets.items() if b.samples
        }
        self._buckets.clear()
        return out
