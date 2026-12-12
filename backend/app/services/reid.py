"""Cross-camera person re-identification by appearance.

The edge box describes each person in an event's frame with an appearance
vector (``agent/pipeline/reid.py``: clothing colour, brightness and texture
by body stripe, or an OSNet-style ONNX model when the box has one). Each
descriptor has its own thresholds (``thresholds``), measured on recorded
CCTV with ``agent/pipeline/tools/footage_eval.py``. Vectors
are stored per event in ``person_sightings``. Given one event, this module
finds events at the same site within a time window whose people look alike,
and strings the best match per camera into a trail.

A score is cosine similarity between vectors from the same descriptor, so it
answers "how alike do these two people look", not "is this the same person".
Same clothes on two people score high; one person who takes off a jacket
scores low; infrared night frames carry no colour. Every response says so.

Opt-in per org (``organizations.settings['reid_enabled']``, off by default):
nothing is described on the box or stored here until an owner turns it on.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.dependencies import scope_to_sites
from app.models.camera import Camera
from app.models.camera_connection import CameraConnection
from app.models.event import Event
from app.models.organization import Organization
from app.models.person_sighting import PersonSighting
from app.models.user import User

SETTINGS_KEY = "reid_enabled"
MAX_PEOPLE_PER_EVENT = 8
MAX_DIMS = 2048

CAVEAT = (
    "Appearance similarity, not identity: people dressed alike score high, "
    "someone who changes clothing scores low, and night (infrared) frames "
    "carry no colour. Confirm by looking at the snapshots."
)


def reid_enabled(org: Organization | None) -> bool:
    return bool(org is not None and (org.settings or {}).get(SETTINGS_KEY))


def _clean_vector(raw) -> list[float] | None:
    if not isinstance(raw, list) or not (8 <= len(raw) <= MAX_DIMS):
        return None
    try:
        vec = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in vec):
        return None
    norm = math.sqrt(sum(v * v for v in vec))
    if norm < 1e-6:
        return None
    return [v / norm for v in vec]


def sightings_from_payload(event: Event, appearance) -> list[PersonSighting]:
    """Validate the box's ``appearance`` list into rows; bad entries are skipped."""
    rows: list[PersonSighting] = []
    if not isinstance(appearance, list):
        return rows
    for item in appearance[:MAX_PEOPLE_PER_EVENT]:
        if not isinstance(item, dict):
            continue
        vec = _clean_vector(item.get("vector"))
        model = item.get("model")
        bbox = item.get("bbox")
        if vec is None or not isinstance(model, str) or not (0 < len(model) <= 64):
            continue
        if not (isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox)):
            continue
        rows.append(PersonSighting(
            org_id=event.org_id, site_id=event.site_id, camera_id=event.camera_id,
            event_id=event.id, timestamp=event.timestamp, bbox=[int(v) for v in bbox],
            model=model, embedding=vec,
        ))
    return rows


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


@dataclass(frozen=True)
class Thresholds:
    min_score: float
    strong: float
    rule_out: float


# Boxes not yet upgraded still send stripes-v1 (measured the same way).
STRIPES_V1 = Thresholds(0.88, 0.93, 0.38)


def thresholds(model: str) -> Thresholds:
    """Cosine scores are only comparable within one descriptor: an ONNX
    network's "same person" sits far lower than the stripes descriptors'."""
    if model.startswith("onnx:"):
        return Thresholds(settings.reid_onnx_min_score, settings.reid_onnx_strong_score,
                          settings.reid_onnx_rule_out_score)
    if model == "stripes-v1":
        return STRIPES_V1
    return Thresholds(settings.reid_min_score, settings.reid_strong_score, settings.reid_rule_out_score)


def strength(score: float, model: str = "stripes-v2") -> str:
    return "strong" if score >= thresholds(model).strong else "possible"


async def appearance_matches(
    db: AsyncSession,
    user: User,
    event: Event,
    window_minutes: int,
    min_score: float | None = None,
    limit: int = 20,
) -> dict:
    """Events at the event's site, within ``window_minutes`` either side,
    with someone who looks like someone in this event.

    One entry per matching event (its best person pair). ``trail`` keeps the
    best match per camera, in time order, with the seed event in its place.
    """
    seeds = (await db.execute(
        select(PersonSighting).where(PersonSighting.event_id == event.id)
    )).scalars().all()
    # No explicit floor: each descriptor's own (see ``thresholds``).
    floor = {m: (min_score if min_score is not None else thresholds(m).min_score)
             for m in {s.model for s in seeds}}
    base = {"people": len(seeds), "matches": [], "trail": [], "caveat": CAVEAT,
            "window_minutes": window_minutes,
            "min_score": min_score if min_score is not None else (min(floor.values()) if floor else None)}
    if not seeds:
        return base

    window = timedelta(minutes=window_minutes)
    q = (
        select(PersonSighting, Camera.name)
        .join(Camera, Camera.id == PersonSighting.camera_id)
        .where(
            PersonSighting.org_id == event.org_id,
            PersonSighting.site_id == event.site_id,
            PersonSighting.event_id != event.id,
            PersonSighting.model.in_({s.model for s in seeds}),
            PersonSighting.timestamp >= event.timestamp - window,
            PersonSighting.timestamp <= event.timestamp + window,
            Camera.deleted_at.is_(None),
        )
        .order_by(PersonSighting.timestamp)
        .limit(5000)
    )
    q = scope_to_sites(q, PersonSighting.site_id, user)
    rows = (await db.execute(q)).all()

    best: dict[uuid.UUID, dict] = {}
    for s, camera_name in rows:
        for seed in seeds:
            if seed.model != s.model:
                continue
            score = cosine(seed.embedding, s.embedding)
            if score < floor[s.model]:
                continue
            cur = best.get(s.event_id)
            if cur is None or score > cur["score"]:
                best[s.event_id] = {
                    "event_id": s.event_id, "camera_id": s.camera_id, "camera_name": camera_name,
                    "timestamp": s.timestamp, "score": round(score, 3), "strength": strength(score, s.model),
                    "bbox": s.bbox, "seed_bbox": seed.bbox,
                }
    if not best:
        return base

    events = {
        e.id: e for e in (await db.execute(select(Event).where(Event.id.in_(best)))).scalars()
    }
    neighbours = await _neighbours(db, event.site_id, event.camera_id)
    matches = []
    for m in best.values():
        e = events.get(m["event_id"])
        if e is None:
            continue
        m.update(event_type=e.event_type, severity=e.severity, snapshot_url=e.snapshot_url,
                 same_camera=m["camera_id"] == event.camera_id,
                 adjacent=m["camera_id"] in neighbours)
        matches.append(m)
    matches.sort(key=lambda m: -m["score"])
    matches = matches[:limit]

    per_camera: dict[uuid.UUID, dict] = {}
    for m in matches:
        if m["same_camera"]:
            continue
        cur = per_camera.get(m["camera_id"])
        if cur is None or m["score"] > cur["score"]:
            per_camera[m["camera_id"]] = m
    seed_cam = (await db.execute(select(Camera.name).where(Camera.id == event.camera_id))).scalar_one_or_none()
    trail = [{"event_id": event.id, "camera_id": event.camera_id, "camera_name": seed_cam or "",
              "timestamp": event.timestamp, "score": None, "seed": True}]
    trail += [{"event_id": m["event_id"], "camera_id": m["camera_id"], "camera_name": m["camera_name"],
               "timestamp": m["timestamp"], "score": m["score"], "seed": False}
              for m in per_camera.values()]
    trail.sort(key=lambda t: t["timestamp"])
    base.update(matches=matches, trail=trail if len(trail) > 1 else [])
    return base


async def _neighbours(db: AsyncSession, site_id: uuid.UUID, camera_id: uuid.UUID) -> set[uuid.UUID]:
    rows = (await db.execute(
        select(CameraConnection).where(
            CameraConnection.site_id == site_id,
            (CameraConnection.camera_a_id == camera_id) | (CameraConnection.camera_b_id == camera_id),
        )
    )).scalars().all()
    return {c.camera_b_id if c.camera_a_id == camera_id else c.camera_a_id for c in rows}

