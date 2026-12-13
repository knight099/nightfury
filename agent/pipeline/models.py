from dataclasses import dataclass, field
from datetime import datetime

# Produced on the box from pose/counting, never by YOLO's gate or a vision
# model: enabling them must not push every frame to Gemini, and the vision
# prompt must not ask for them.
EDGE_ONLY_EVENT_TYPES = {"person_down", "crowd_spike", "occupancy_count"}


def scale_zones(zones: list[dict], width: int, height: int) -> list[dict]:
    """Zones in pixels for a frame of this size.

    The dashboard's zone editor saves points as fractions of the image (0-1);
    agentic setup proposals save pixels. A zone whose every coordinate is
    within 0-1 is taken as fractional and scaled; anything else is kept.
    """
    out = []
    for z in zones or []:
        pts = z.get("points") or []
        try:
            fractional = bool(pts) and all(0 <= float(c) <= 1 for p in pts for c in p[:2])
        except (TypeError, ValueError):
            fractional = False
        if fractional:
            z = {**z, "points": [[p[0] * width, p[1] * height] for p in pts]}
        out.append(z)
    return out


@dataclass
class CameraConfig:
    camera_id: str
    org_id: str
    name: str
    ingest_mode: str  # rtsp_pull, rtmp_push, srt_push
    site_id: str = ""
    site_name: str = ""
    rtsp_url: str | None = None
    stream_key: str | None = None
    enabled_events: list[str] = field(default_factory=lambda: ["person", "vehicle", "intrusion"])
    detection_zones: list[dict] = field(default_factory=list)
    step_sequence: list[dict] = field(default_factory=list)
    # Operator-drawn line segments for footfall counting.
    counting_lines: list[dict] = field(default_factory=list)
    sensitivity: str = "medium"
    timezone: str = "Asia/Kolkata"
    idle_fps: float = 1.0
    active_fps: float = 5.0
    # Org has cross-camera re-identification on: describe people per event.
    reid: bool = False

    @classmethod
    def from_assignment(cls, a: dict) -> "CameraConfig":
        return cls(
            camera_id=a["camera_id"],
            org_id=a["org_id"],
            name=a.get("name", ""),
            ingest_mode=a["ingest_mode"],
            site_id=a.get("site_id", ""),
            site_name=a.get("site_name", ""),
            rtsp_url=a.get("rtsp_url"),
            stream_key=a.get("stream_key"),
            enabled_events=a.get("enabled_events", ["person", "vehicle", "intrusion"]),
            detection_zones=a.get("detection_zones", []),
            step_sequence=a.get("step_sequence", []),
            counting_lines=a.get("counting_lines", []),
            sensitivity=a.get("sensitivity", "medium"),
            timezone=a.get("timezone", "UTC"),
            idle_fps=float(a.get("idle_fps", 1.0)),
            active_fps=float(a.get("active_fps", 5.0)),
            reid=bool(a.get("reid", False)),
        )


@dataclass
class BoundingBox:
    x1: int
    y1: int
    x2: int
    y2: int
    label: str


@dataclass
class DetectedEvent:
    event_type: str
    confidence: float
    severity: str
    description: str
    bounding_boxes: list[BoundingBox] = field(default_factory=list)
    zone: str | None = None
    # Which model produced this event (e.g. "gemini-2.5-flash", "gpt-4.1-mini").
    # None = not a vision-model event; the packager falls back to its default.
    ai_model: str | None = None
    # Task-agent events: agent_spec_id, rule_id, plan_hash (metadata_extra).
    metadata: dict | None = None


@dataclass
class TimestampedFrame:
    frame: "numpy.ndarray"
    timestamp: float
