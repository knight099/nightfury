"""Possible person down: someone lying still, from pose keypoints.

NOT VALIDATED. This is a geometric heuristic on YOLO26n-pose output, with no
labelled fall footage behind its thresholds. It looks for a tracked person
whose box is wider than tall and whose torso is near horizontal, held for
``PERSON_DOWN_SECONDS`` over at least ``PERSON_DOWN_MIN_SAMPLES`` sampled
frames. Known misses and false alarms:

* Someone lying on a sofa, bed or bench reads as down. Use it on cameras
  where nobody should be lying (corridors, stairwells, warehouse floors).
* A person seen end-on (feet toward the camera) keeps a tall box; missed.
* Occluded hips/shoulders fall back to box shape alone, which is weaker.

It does not detect the fall itself, only the lying-still state after it. The
event carries a ``yolo26n-pose`` model name, so a call or siren rule gets
Gemini's confirmation first (backend alert_verification).
"""
import math
from dataclasses import dataclass

from config import config
from models import BoundingBox, DetectedEvent
from pose_detector import KP

LYING_ASPECT = 1.3          # box width / height, with torso evidence
LYING_ASPECT_NO_TORSO = 1.8  # box shape alone needs to be clearer
LYING_TORSO_TILT_DEG = 60.0  # 0 = upright, 90 = horizontal


def torso_tilt(keypoints, min_conf: float) -> float | None:
    pts = {}
    for name in ("left_shoulder", "right_shoulder", "left_hip", "right_hip"):
        x, y, c = keypoints[KP[name]]
        if c >= min_conf:
            pts[name] = (x, y)
    sh = [pts[n] for n in ("left_shoulder", "right_shoulder") if n in pts]
    hp = [pts[n] for n in ("left_hip", "right_hip") if n in pts]
    if not sh or not hp:
        return None
    sx, sy = sum(p[0] for p in sh) / len(sh), sum(p[1] for p in sh) / len(sh)
    hx, hy = sum(p[0] for p in hp) / len(hp), sum(p[1] for p in hp) / len(hp)
    if abs(hx - sx) < 1e-6 and abs(hy - sy) < 1e-6:
        return None
    return math.degrees(math.atan2(abs(hx - sx), abs(hy - sy)))


def is_lying(pose, min_conf: float = 0.3) -> bool:
    pre = getattr(pose, "lying", None)
    if pre is not None and min_conf == config.pose_keypoint_confidence:
        return pre  # worked out by the Rust pose engine
    b = pose.bbox
    w, h = b.x2 - b.x1, b.y2 - b.y1
    if w <= 0 or h <= 0:
        return False
    aspect = w / h
    tilt = torso_tilt(pose.keypoints, min_conf)
    if tilt is None:
        return aspect >= LYING_ASPECT_NO_TORSO
    return aspect >= LYING_ASPECT and tilt >= LYING_TORSO_TILT_DEG


@dataclass
class _State:
    since: float | None = None
    samples: int = 0
    alerted: bool = False
    last_seen: float = 0.0


class PersonDownMonitor:
    """One per camera. Fires once per lying spell per track; re-arms when the
    person is seen upright again or the track is lost."""

    def __init__(self, hold_seconds: float | None = None, min_samples: int | None = None,
                 ttl_seconds: float = 30.0):
        self.hold = config.person_down_seconds if hold_seconds is None else hold_seconds
        self.min_samples = config.person_down_min_samples if min_samples is None else min_samples
        self.ttl = ttl_seconds
        self._states: dict[int, _State] = {}

    def update(self, tracks, now: float, min_conf: float = 0.3) -> list[DetectedEvent]:
        events = []
        for t in tracks:
            st = self._states.setdefault(t.track_id, _State())
            st.last_seen = now
            if not is_lying(t.pose, min_conf):
                st.since, st.samples, st.alerted = None, 0, False
                continue
            if st.since is None:
                st.since = now
            st.samples += 1
            held = now - st.since
            if not st.alerted and held >= self.hold and st.samples >= self.min_samples:
                st.alerted = True
                b = t.pose.bbox
                events.append(DetectedEvent(
                    event_type="person_down",
                    confidence=0.6,
                    severity="high",
                    description=(
                        f"Possible person down: lying still for {int(held)}s "
                        "(pose estimate, not verified)"
                    ),
                    bounding_boxes=[BoundingBox(x1=b.x1, y1=b.y1, x2=b.x2, y2=b.y2, label="person_down")],
                    ai_model="yolo26n-pose",
                ))
        for tid, st in list(self._states.items()):
            if now - st.last_seen > self.ttl:
                del self._states[tid]
        return events
