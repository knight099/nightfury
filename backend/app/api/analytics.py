"""Analytics: event trends, busiest hours and cameras, review outcomes,
footfall and occupancy, over the last N days.

Aggregates only; days and hours are in the org's timezone so "busiest hour"
means the customer's hour, not UTC. Scoped to the caller's org and sites.
"""
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, scope_to_sites
from app.models.camera import Camera
from app.models.event import Event
from app.models.footfall_count import FootfallCount
from app.models.occupancy_count import OccupancyCount
from app.models.organization import Organization
from app.models.user import User
from app.schemas.analytics import (
    AnalyticsResponse,
    CameraCount,
    DayFootfall,
    DayOccupancy,
    DayReview,
    DayTypeCount,
    HourCount,
)

router = APIRouter(prefix="/api/analytics", tags=["analytics"])

CAVEAT = (
    "Footfall and occupancy are estimated from camera detections without "
    "identifying anyone: reliable as trends, not exact counts."
)


def _scoped(q, model, user: User, site_id: uuid.UUID | None):
    q = q.where(model.org_id == user.org_id)
    if site_id:
        q = q.where(model.site_id == site_id)
    return scope_to_sites(q, model.site_id, user)


@router.get("", response_model=AnalyticsResponse)
async def analytics(
    days: int = Query(30, ge=1, le=365),
    site_id: uuid.UUID | None = Query(None),
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    org = await db.get(Organization, user.org_id) if user.org_id else None
    tz = (org.timezone if org else None) or "UTC"
    since = datetime.now(timezone.utc) - timedelta(days=days)

    local_ts = func.timezone(tz, Event.timestamp)
    day = func.to_char(func.date_trunc("day", local_ts), "YYYY-MM-DD")

    def ev(q):
        return _scoped(q.where(Event.timestamp >= since), Event, user, site_id)

    by_day = (await db.execute(ev(
        select(day.label("d"), Event.event_type, func.count()).group_by("d", Event.event_type).order_by("d")
    ))).all()

    hour = func.extract("hour", local_ts).label("h")
    by_hour = dict((await db.execute(ev(select(hour, func.count()).group_by("h")))).all())

    by_severity = dict((await db.execute(ev(select(Event.severity, func.count()).group_by(Event.severity)))).all())

    top = (await db.execute(ev(
        select(Event.camera_id, Camera.name, func.count().label("n"))
        .join(Camera, Camera.id == Event.camera_id)
        .group_by(Event.camera_id, Camera.name)
        .order_by(func.count().desc())
        .limit(10)
    ))).all()

    review = (await db.execute(ev(
        select(
            day.label("d"),
            func.count(Event.feedback),
            func.count(case((Event.feedback == "rejected", 1))),
        ).group_by("d").order_by("d")
    ))).all()

    f_day = func.to_char(func.date_trunc("day", func.timezone(tz, FootfallCount.bucket_at)), "YYYY-MM-DD")
    footfall = (await db.execute(_scoped(
        select(f_day.label("d"), func.sum(FootfallCount.count_in), func.sum(FootfallCount.count_out))
        .where(FootfallCount.bucket_at >= since).group_by("d").order_by("d"),
        FootfallCount, user, site_id,
    ))).all()

    o_day = func.to_char(func.date_trunc("day", func.timezone(tz, OccupancyCount.bucket_at)), "YYYY-MM-DD")
    occupancy = (await db.execute(_scoped(
        select(o_day.label("d"), func.max(OccupancyCount.peak))
        .where(OccupancyCount.bucket_at >= since, OccupancyCount.zone_name == "_frame")
        .group_by("d").order_by("d"),
        OccupancyCount, user, site_id,
    ))).all()

    return AnalyticsResponse(
        days=days,
        timezone=tz,
        total_events=sum(by_severity.values()),
        by_day=[DayTypeCount(day=d, event_type=t, count=n) for d, t, n in by_day],
        by_hour=[HourCount(hour=h, count=int(by_hour.get(h, 0) or by_hour.get(float(h), 0))) for h in range(24)],
        by_severity=by_severity,
        top_cameras=[CameraCount(camera_id=str(c), camera_name=name, count=n) for c, name, n in top],
        review=[DayReview(day=d, reviewed=r, rejected=x) for d, r, x in review],
        footfall=[DayFootfall(day=d, count_in=int(i or 0), count_out=int(o or 0)) for d, i, o in footfall],
        occupancy=[DayOccupancy(day=d, peak=int(p or 0)) for d, p in occupancy],
        estimate_caveat=CAVEAT,
    )
