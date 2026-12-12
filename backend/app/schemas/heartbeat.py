from pydantic import BaseModel, ConfigDict, Field


class CameraHeartbeat(BaseModel):
    """Per-camera health inside a batched agent heartbeat."""

    camera_id: str
    status: str = "online"
    # Line-crossing counts accumulated since the previous heartbeat:
    # {line_name: {"in": n, "out": n}}. Drained agent-side, so each bucket is
    # reported exactly once — a dropped heartbeat loses that interval rather
    # than double-counting the next.
    footfall: dict[str, dict[str, int]] | None = None
    # Cumulative frames decoded for this camera since the pipeline started.
    # Onboarding's "stream verified" step needs to know a frame was actually
    # decoded, not just that a stream object exists — see
    # agent/pipeline/camera_worker.py::heartbeat_payload.
    frames_processed: int = 0
    # People counted inside each detection zone since the previous heartbeat
    # ("_frame" = whole image): {zone: {"peak": n, "mean": x, "samples": k}}.
    occupancy: dict[str, dict] | None = None
    # Provider-reported vision usage since the previous heartbeat, drained
    # agent-side: [{provider, model, calls, input_tokens, output_tokens}].
    ai_usage: list[dict] | None = None

    model_config = ConfigDict(extra="allow")  # free-form per-camera metrics


class EventBacklog(BaseModel):
    pending: int = 0
    oldest_seconds: int | None = None
    bytes: int = 0
    dropped: int = 0


class SystemLoad(BaseModel):
    """Whole-box CPU and memory, as the pipeline sees it."""
    cpu_percent: float = Field(ge=0, le=100)
    memory_used_mb: int = Field(ge=0)
    memory_total_mb: int = Field(ge=0)


class HeartbeatRequest(BaseModel):
    """One heartbeat post.

    Two shapes are accepted on the same endpoint:

    * **Batched (current)** — one post per agent carrying every camera in
      ``cameras``, plus the agent's self-reported capacity and load state.
    * **Single-camera (legacy)** — ``camera_id``/``status`` at the top level.

    The legacy shape is still accepted because agents update independently of
    the backend: a box running the old pipeline must keep reporting health
    across a backend deploy rather than going dark until someone updates it.

    The batched shape exists because the per-camera shape does not scale. The
    old pipeline posted one HTTP request and one row update per camera every
    ``health_report_interval``; at 400 cameras that is ~13 requests/sec and
    ~13 writes/sec, permanently, purely for health reporting.
    """

    worker_id: str | None = None

    # Batched shape
    cameras: list[CameraHeartbeat] | None = None
    # Agent's own view of how many cameras it can run, and where it stands
    # against that. See agent/pipeline/capacity.py.
    capacity_cameras: int | None = None
    capacity_source: str | None = None  # "declared" | "measured"
    load_state: str | None = None  # "ok" | "degraded" | "over_capacity"
    load_reason: str | None = None
    # Cameras the agent was assigned but could not start. These become
    # `unassigned` so the fleet view can surface them and the reconciler can
    # place them elsewhere — never silently dropped.
    rejected_cameras: list[str] | None = None
    # Persist-first outbox on the box: {"pending": n, "oldest_seconds": s,
    # "bytes": b, "dropped": d}. Absent from boxes older than the outbox.
    event_backlog: EventBacklog | None = None
    system: SystemLoad | None = None

    # Legacy single-camera shape
    camera_id: str | None = None
    status: str | None = None


    model_config = ConfigDict(extra="allow")  # preserve today's free-form **metrics passthrough
