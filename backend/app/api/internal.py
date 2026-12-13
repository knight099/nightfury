"""Internal endpoints called by stream workers (authenticated via API key)."""
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.core import edge_protocol
from app.core.dependencies import verify_worker_key
from app.models.agent import Agent
from app.models.camera import Camera
from app.models.event import Event
from app.models.edge_ai_usage import EdgeAIUsage
from app.models.footfall_count import FootfallCount
from app.models.occupancy_count import OccupancyCount
from app.services.vision_pricing import vision_cost
from app.models.organization import Organization
from app.schemas.assignment import Assignment, AssignmentsResponse
from app.schemas.event import CreateEventRequest, EventResponse
from app.schemas.heartbeat import HeartbeatRequest
from app.services import agent_power, reid
from app.services import action_dispatcher
from app.services import agent_specs
from app.services.alert_service import alert_service
from app.services.camera_placement import reconcile_site
from app.services.gcs import sign_gcs_url
from app.ws.events import broadcast_to_org

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Depends(verify_worker_key)])


async def _existing_event(db: AsyncSession, org_id, client_event_id: str):
    return (
        await db.execute(
            select(Event.id).where(
                Event.org_id == org_id, Event.client_event_id == client_event_id
            )
        )
    ).scalar_one_or_none()


async def _broadcast_event(org_id: str, message: dict) -> None:
    try:
        await broadcast_to_org(org_id, message)
        await broadcast_to_org("all", message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ws broadcast failed: %s", exc)


def _principal_camera_filter(principal: dict) -> list:
    """Camera filters implied by the authenticated internal principal.

    The static worker key (cloud-VM fallback) is fleet-wide by design. A
    device token is bound to one org, so it may only ever touch that org's
    cameras — a camera UUID from another tenant must look like it does not
    exist.
    """
    if principal.get("kind") == "agent":
        return [Camera.org_id == principal["org_id"]]
    return []


@router.get("/time")
async def server_time() -> dict:
    """Server clock for the box's NTP-style offset estimate (t1 = receive,
    t2 = send, epoch milliseconds). Boxes align observation timestamps with
    it when they have no PTP clock, so fused audio/video/sensor rules and
    events from different boxes share one timeline."""
    import time as _time

    t1 = _time.time_ns() / 1e6
    return {"t1": t1, "t2": _time.time_ns() / 1e6}


@router.post("/events", response_model=dict, status_code=201)
async def ingest_event(
    request: Request,
    body: CreateEventRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    if not edge_protocol.supported(
        body.schema_version,
        edge_protocol.OLDEST_EVENT_SCHEMA_VERSION,
        edge_protocol.EVENT_SCHEMA_VERSION,
    ):
        # 426, not 422: the outbox keeps the event until one side upgrades.
        raise HTTPException(
            status_code=426,
            detail=(
                f"unsupported event schema_version; this backend accepts "
                f"{edge_protocol.OLDEST_EVENT_SCHEMA_VERSION}-{edge_protocol.EVENT_SCHEMA_VERSION}"
            ),
        )
    principal = getattr(request.state, "internal_principal", None) or {}
    result = await db.execute(
        select(Camera).where(
            Camera.id == body.camera_id,
            Camera.deleted_at.is_(None),
            *_principal_camera_filter(principal),
        )
    )
    camera = result.scalar_one_or_none()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")

    if body.client_event_id:
        existing = await _existing_event(db, camera.org_id, body.client_event_id)
        if existing is not None:
            # A retry of an event already stored: same answer, no second
            # event, no second round of alerts.
            return {"event_id": str(existing), "alerts_triggered": 0, "duplicate": True}

    # Device identity comes from authentication, never from the payload.
    metadata = dict(body.metadata_extra)
    metadata.pop("source_agent_id", None)
    source = principal.get("agent_id") or camera.agent_id
    if source:
        metadata["source_agent_id"] = str(source)

    event = Event(
        org_id=camera.org_id,
        camera_id=camera.id,
        site_id=camera.site_id,
        timestamp=body.timestamp,
        event_type=body.event_type,
        confidence=body.confidence,
        severity=body.severity,
        description=body.description,
        bounding_boxes=body.bounding_boxes,
        snapshot_url=body.snapshot_url,
        clip_url=body.clip_url,
        ai_model=body.ai_model,
        ai_response_raw=body.ai_response_raw,
        metadata_extra=metadata,
        client_event_id=body.client_event_id,
    )
    try:
        async with db.begin_nested():
            db.add(event)
            await db.flush()
    except IntegrityError:
        # Two deliveries of the same event raced; the other one won.
        existing = await _existing_event(db, camera.org_id, body.client_event_id or "")
        if existing is None:
            raise
        return {"event_id": str(existing), "alerts_triggered": 0, "duplicate": True}

    if body.appearance:
        org = await db.get(Organization, camera.org_id)
        if reid.reid_enabled(org):
            sightings = reid.sightings_from_payload(event, body.appearance)
            if sightings:
                db.add_all(sightings)
                await db.flush()

    # A task agent's event: its spec must belong to this org; a shadow agent's
    # events are kept (to judge it) but never alert.
    task = await agent_specs.spec_for_event(db, camera.org_id, metadata)
    if metadata.get("agent_spec_id") and task is None:
        metadata.pop("agent_spec_id", None)
        event.metadata_extra = metadata
    if task is not None and task.status != "live":
        event.metadata_extra = {**metadata, "agent_shadow": True}
        alerts_triggered = 0
    else:
        alerts_triggered = await alert_service.evaluate_event(event, db)
    # Commit before answering: the box deletes the event from its outbox on
    # 201. get_db (scope="function") would also commit before the response;
    # committing here keeps the order explicit at the one route it matters most.
    await db.commit()
    if alerts_triggered and settings.action_worker_enabled:
        # Deliver right after the response instead of waiting for the next
        # poll; the background loop still covers retries and anything missed.
        background.add_task(action_dispatcher.drain_now)

    try:
        payload = EventResponse.model_validate(event).model_dump(mode="json")
        payload["snapshot_url"] = sign_gcs_url(event.snapshot_url)
        if event.clip_url:
            payload["clip_url"] = sign_gcs_url(event.clip_url)
        message = {"type": "event.created", "event": payload}
        # After the response, i.e. after the request's commit: a dashboard
        # must never be told about an event it cannot yet load, or one that
        # was rolled back.
        background.add_task(_broadcast_event, str(event.org_id), message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ws broadcast failed for event %s: %s", event.id, exc)

    return {"event_id": str(event.id), "alerts_triggered": alerts_triggered}


@router.get("/assignments", response_model=AssignmentsResponse)
async def list_assignments(
    request: Request,
    response: Response,
    if_none_match: str | None = Header(default=None, alias="If-None-Match"),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Return the cameras THIS caller should be processing.

    Scoping is derived from the authenticated principal that
    ``verify_worker_key`` already resolved — never from a client-supplied
    identifier. An agent's device token proves which agent (and which org) is
    asking; trusting a ``worker_id`` query parameter for that would let any
    valid token read any other org's cameras.

    Two principals, two behaviours:

    * ``agent`` (edge box, the default deployment) — only cameras placed on
      this agent by the placement reconciler. Supports If-None-Match/304.
    * ``worker`` (cloud-VM fallback) — the org-wide list, as before. That path
      has no per-agent placement and no agent row to scope by, so its previous
      behaviour is preserved deliberately rather than by omission.
    """
    principal = getattr(request.state, "internal_principal", None) or {}

    stmt = (
        select(Camera, Organization.timezone, Organization.settings)
        .join(Organization, Camera.org_id == Organization.id)
        .where(
            Camera.ingest_mode.in_(["rtsp_pull", "rtmp_push"]),
            Camera.deleted_at.is_(None),
            Organization.deleted_at.is_(None),
        )
    )

    assignment_version: int | None = None
    if principal.get("kind") == "agent":
        agent_id = principal["agent_id"]
        agent = (
            await db.execute(select(Agent).where(Agent.id == agent_id))
        ).scalar_one_or_none()
        if agent is None:
            raise HTTPException(status_code=401, detail="unknown agent")

        assignment_version = agent.assignment_version
        etag = f'"{agent_id}:{assignment_version}"'
        response.headers["ETag"] = etag
        if if_none_match == etag:
            # Returned as a bare Response, not a serialised model: a 304 must
            # not carry a body, and returning the model here would attach one
            # (with a Content-Length some proxies reject).
            return Response(status_code=304, headers={"ETag": etag})

        stmt = stmt.where(
            Camera.org_id == agent.org_id,
            Camera.agent_id == agent_id,
        )

    result = await db.execute(stmt)
    rows = result.all()

    assignments = [
        Assignment(
            camera_id=camera.id,
            org_id=camera.org_id,
            name=camera.name,
            ingest_mode=camera.ingest_mode,
            rtsp_url=camera.rtsp_url,
            stream_key=camera.stream_key,
            enabled_events=list(camera.enabled_events or []),
            detection_zones=list(camera.detection_zones or []),
            step_sequence=list(camera.step_sequence or []),
            counting_lines=list(camera.counting_lines or []),
            sensitivity=camera.sensitivity,
            idle_fps=camera.idle_fps,
            active_fps=camera.active_fps,
            timezone=tz or "UTC",
            reid=bool((org_settings or {}).get(reid.SETTINGS_KEY)),
        )
        for camera, tz, org_settings in rows
    ]
    plans: list[dict] = []
    if principal.get("kind") == "agent":
        plans = await agent_specs.plans_for_node(db, agent)
    return AssignmentsResponse(
        assignments=assignments, assignment_version=assignment_version, agents=plans
    )


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


@router.post("/heartbeat", status_code=200)
async def worker_heartbeat(
    request: Request, body: HeartbeatRequest, db: AsyncSession = Depends(get_db, scope="function")
):
    """Accept a batched agent heartbeat, or a legacy single-camera one.

    Also the natural place to reconcile placement: it is already a write path,
    it fires every ~30s, and it carries the agent's current capacity. That
    makes the fleet self-healing — a site with unassigned cameras and a box
    with spare capacity resolves itself on the next beat, with no operator
    action and no separate scheduler.
    """
    principal = getattr(request.state, "internal_principal", None) or {}
    now = datetime.now(timezone.utc)

    # Normalise both wire shapes into one list.
    if body.cameras is not None:
        reports = [(c.camera_id, c.status) for c in body.cameras]
    elif body.camera_id:
        reports = [(body.camera_id, body.status or "online")]
    else:
        reports = []

    rejected = {r for r in (body.rejected_cameras or [])}
    footfall_by_camera = {
        c.camera_id: c.footfall for c in (body.cameras or []) if c.footfall
    }
    frames_by_camera = {
        c.camera_id: c.frames_processed for c in (body.cameras or [])
    }

    camera_ids = [cid for cid in (_parse_uuid(c) for c, _ in reports) if cid is not None]
    cameras_by_id: dict[uuid.UUID, Camera] = {}
    if camera_ids:
        filters = _principal_camera_filter(principal)
        if principal.get("kind") == "agent":
            # A box may only report on cameras placed on it: another box in
            # the same org must not be able to flip this box's cameras.
            filters.append(Camera.agent_id == principal["agent_id"])
        rows = await db.execute(
            select(Camera).where(
                Camera.id.in_(camera_ids), Camera.deleted_at.is_(None), *filters
            )
        )
        cameras_by_id = {c.id: c for c in rows.scalars().all()}

    for raw_id, status_value in reports:
        camera_id = _parse_uuid(raw_id)
        if camera_id is None:
            continue
        camera = cameras_by_id.get(camera_id)
        if camera is None:
            continue
        # An agent that could not start a camera must not also mark it online.
        camera.status = "unassigned" if raw_id in rejected else status_value
        # last_frame_at must mean "we have decoded video from this camera",
        # not "the box mentioned this camera". Onboarding shows the customer
        # a green "Camera connected" off this field, and a pipeline that has
        # opened a stream but never decoded a frame is exactly the failure
        # that check exists to catch.
        if raw_id not in rejected and frames_by_camera.get(raw_id, 0) > 0:
            camera.last_frame_at = now
        camera.worker_id = body.worker_id

    # Persist footfall buckets. Rows are only written for lines that actually
    # counted something, so an idle camera costs no storage.
    for raw_id, lines in footfall_by_camera.items():
        camera_id = _parse_uuid(raw_id)
        camera = cameras_by_id.get(camera_id) if camera_id else None
        if camera is None:
            continue
        for line_name, counts in (lines or {}).items():
            c_in = int(counts.get("in", 0) or 0)
            c_out = int(counts.get("out", 0) or 0)
            if c_in == 0 and c_out == 0:
                continue
            db.add(
                FootfallCount(
                    org_id=camera.org_id,
                    site_id=camera.site_id,
                    camera_id=camera.id,
                    line_name=str(line_name)[:100],
                    bucket_at=now,
                    count_in=c_in,
                    count_out=c_out,
                )
            )

    # Persist occupancy buckets; a zone nobody stood in costs no row.
    for c in body.cameras or []:
        camera_id = _parse_uuid(c.camera_id)
        camera = cameras_by_id.get(camera_id) if camera_id else None
        if camera is None or not c.occupancy:
            continue
        for zone_name, o in list(c.occupancy.items())[:50]:
            try:
                peak, mean, samples = int(o.get("peak", 0)), float(o.get("mean", 0)), int(o.get("samples", 0))
            except (TypeError, ValueError, AttributeError):
                continue
            if peak <= 0 or samples <= 0:
                continue
            db.add(
                OccupancyCount(
                    org_id=camera.org_id,
                    site_id=camera.site_id,
                    camera_id=camera.id,
                    zone_name=str(zone_name)[:100],
                    bucket_at=now,
                    peak=min(peak, 10_000),
                    mean=max(0.0, min(mean, 10_000.0)),
                    samples=samples,
                )
            )

    # Persist vision usage buckets (only cameras that made calls report any).
    for c in body.cameras or []:
        camera_id = _parse_uuid(c.camera_id)
        camera = cameras_by_id.get(camera_id) if camera_id else None
        if camera is None or not c.ai_usage:
            continue
        for u in c.ai_usage[:20]:
            row = _usage_row(camera, u, now)
            if row is not None:
                db.add(row)

    agent_id = principal.get("agent_id")
    agent: Agent | None = None
    if agent_id is not None:
        agent = (
            await db.execute(select(Agent).where(Agent.id == agent_id))
        ).scalar_one_or_none()

    if agent is not None:
        agent.last_seen_at = now
        agent_power.mark_awake(agent, now)
        # Recovery from failover. The fleet-health sweep marks a silent agent
        # "offline", which makes placement treat it as unusable. Without this
        # line that flip is permanent: the box would keep heartbeating, keep
        # being skipped by the reconciler, and never get cameras back.
        if agent.status == "offline":
            logger.info("agent %s is reporting again; returning it to service", agent.id)
            agent.status = "online"
        if body.capacity_cameras is not None:
            agent.capacity_cameras = body.capacity_cameras
        if body.capacity_source is not None:
            agent.capacity_source = body.capacity_source
        if body.load_state is not None:
            agent.load_state = body.load_state
        agent.load_reason = body.load_reason
        if body.event_backlog is not None:
            agent.event_backlog = max(0, body.event_backlog.pending)
            agent.event_backlog_oldest_seconds = body.event_backlog.oldest_seconds
        if body.system is not None:
            agent.cpu_percent = body.system.cpu_percent
            agent.memory_used_mb = body.system.memory_used_mb
            agent.memory_total_mb = body.system.memory_total_mb
        # An agent that has never had a site (paired before this column
        # existed, or paired before any camera was registered) adopts the site
        # of the cameras it is actually serving.
        if agent.site_id is None:
            for camera in cameras_by_id.values():
                if camera.agent_id == agent.id:
                    agent.site_id = camera.site_id
                    break

    await db.flush()

    # Reconcile after the capacity update above, so a capacity change takes
    # effect on the same beat that reported it.
    #
    # Batched heartbeats only. A legacy agent posts once PER CAMERA, so
    # reconciling here would fire one placement pass per camera per round —
    # hundreds per 30s on a large box, for a deployment shape that is
    # single-agent anyway and has nothing to redistribute.
    if agent is not None and body.cameras is not None:
        try:
            await reconcile_site(db, agent.org_id, agent.site_id)
        except Exception as exc:  # noqa: BLE001
            # Placement is an optimisation over an already-working system;
            # a failure here must never cost us the health update.
            logger.warning("placement reconcile failed for agent %s: %s", agent.id, exc)

    if agent is not None:
        extra = body.model_extra or {}
        try:
            if isinstance(extra.get("agents"), list):
                await agent_specs.record_report(db, agent, extra["agents"])
            if body.cameras is not None:
                # Cameras may just have moved between boxes: re-place the
                # site's task agents on the box that now has their cameras.
                await agent_specs.sync_site(db, agent.org_id, agent.site_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("task agent sync failed for agent %s: %s", agent.id, exc)

    return {"status": "ok"}


def _vision_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Write-time snapshot only; reports re-price from tokens (vision_pricing)."""
    return vision_cost(model, input_tokens, output_tokens) or 0.0


def _usage_row(camera: Camera, u: dict, now) -> EdgeAIUsage | None:
    """One reported usage entry -> a row, or None if it is malformed or empty."""
    if not isinstance(u, dict):
        return None
    try:
        calls = max(0, int(u.get("calls") or 0))
        tin = max(0, int(u.get("input_tokens") or 0))
        tout = max(0, int(u.get("output_tokens") or 0))
    except (TypeError, ValueError):
        return None
    if calls == 0 and tin == 0 and tout == 0:
        return None
    model = str(u.get("model") or "unknown")[:100]
    return EdgeAIUsage(
        org_id=camera.org_id,
        site_id=camera.site_id,
        camera_id=camera.id,
        provider=str(u.get("provider") or "unknown")[:20],
        model=model,
        calls=calls,
        input_tokens=tin,
        output_tokens=tout,
        cost_usd=_vision_cost(model, tin, tout),
        bucket_at=now,
    )
