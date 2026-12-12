import uuid
from datetime import datetime

from pydantic import BaseModel


class EventToAlert(BaseModel):
    """Seconds from detection on the box to the provider accepting the first
    notification. Escalation rungs and shadow rows are excluded."""
    samples: int
    p50_seconds: float | None
    p95_seconds: float | None


class RuleNoise(BaseModel):
    rule_id: uuid.UUID
    name: str
    mode: str
    events_matched: int
    events_reviewed: int
    false_alarms: int
    # false_alarms / events_reviewed; None until someone reviews an event.
    false_alarm_rate: float | None


class BoxLoad(BaseModel):
    agent_id: uuid.UUID
    machine_id: str
    cameras: int
    cpu_percent: float | None
    memory_used_mb: int | None
    memory_total_mb: int | None
    cpu_percent_per_camera: float | None
    memory_mb_per_camera: float | None
    last_seen_at: datetime | None


class OpsMetricsResponse(BaseModel):
    days: int
    event_to_alert: EventToAlert
    rules: list[RuleNoise]
    boxes: list[BoxLoad]
