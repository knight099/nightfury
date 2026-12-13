"""Operations numbers: event-to-alert latency, false alarms per rule, box load.

All three come from data already recorded (alert_history, event feedback,
heartbeats); this is the query, not a new pipeline. Scoped to the caller's
org and, for site-restricted users, their sites.
"""
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, scope_to_sites
from app.models.agent import Agent
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.event import Event
from app.models.user import User
from app.schemas.metrics import BoxLoad, EventToAlert, OpsMetricsResponse, RuleNoise

router = APIRouter(prefix="/api/metrics", tags=["metrics"])


async def _event_to_alert(db: AsyncSession, user: User, since: datetime) -> EventToAlert:
    latency = func.extract("epoch", AlertHistory.delivered_at - Event.timestamp)
    q = (
        select(
            func.count(),
            func.percentile_cont(0.5).within_group(latency),
            func.percentile_cont(0.95).within_group(latency),
        )
        .select_from(AlertHistory)
        .join(Event, Event.id == AlertHistory.event_id)
        .where(
            AlertHistory.org_id == user.org_id,
            AlertHistory.status == "sent",
            AlertHistory.escalation_rung.is_(None),
            AlertHistory.delivered_at >= since,
            # A box clock running ahead would give negative latency; such
            # samples say nothing about speed.
            AlertHistory.delivered_at >= Event.timestamp,
        )
    )
    samples, p50, p95 = (await db.execute(scope_to_sites(q, Event.site_id, user))).one()
    return EventToAlert(
        samples=samples,
        p50_seconds=round(p50, 2) if p50 is not None else None,
        p95_seconds=round(p95, 2) if p95 is not None else None,
    )


async def _rule_noise(db: AsyncSession, user: User, since: datetime) -> list[RuleNoise]:
    q = (
        select(
            AlertHistory.rule_id,
            func.count(distinct(AlertHistory.event_id)),
            func.count(distinct(case((Event.feedback.is_not(None), Event.id)))),
            func.count(distinct(case((Event.feedback == "rejected", Event.id)))),
        )
        .join(Event, Event.id == AlertHistory.event_id)
        .where(
            AlertHistory.org_id == user.org_id,
            AlertHistory.rule_id.is_not(None),
            AlertHistory.sent_at >= since,
        )
        .group_by(AlertHistory.rule_id)
    )
    counts = {
        rule_id: (matched, reviewed, rejected)
        for rule_id, matched, reviewed, rejected in (
            await db.execute(scope_to_sites(q, Event.site_id, user))
        ).all()
    }
    rules_q = select(AlertRule).where(AlertRule.org_id == user.org_id, AlertRule.deleted_at.is_(None))
    rules = (await db.execute(scope_to_sites(rules_q, AlertRule.site_id, user))).scalars().all()
    out = []
    for rule in rules:
        matched, reviewed, rejected = counts.get(rule.id, (0, 0, 0))
        out.append(RuleNoise(
            rule_id=rule.id,
            name=rule.name,
            mode=rule.mode,
            events_matched=matched,
            events_reviewed=reviewed,
            false_alarms=rejected,
            false_alarm_rate=round(rejected / reviewed, 3) if reviewed else None,
        ))
    # Noisiest first: that is the rule someone should look at.
    out.sort(key=lambda r: (r.false_alarm_rate or 0, r.events_matched), reverse=True)
    return out


async def _box_load(db: AsyncSession, user: User) -> list[BoxLoad]:
    cameras = (
        select(Camera.agent_id, func.count().label("n"))
        .where(Camera.org_id == user.org_id, Camera.deleted_at.is_(None), Camera.agent_id.is_not(None))
        .group_by(Camera.agent_id)
        .subquery()
    )
    q = (
        select(Agent, func.coalesce(cameras.c.n, 0))
        .outerjoin(cameras, cameras.c.agent_id == Agent.id)
        .where(Agent.org_id == user.org_id)
        .order_by(Agent.machine_id)
    )
    out = []
    for agent, n in (await db.execute(scope_to_sites(q, Agent.site_id, user))).all():
        out.append(BoxLoad(
            agent_id=agent.id,
            machine_id=agent.machine_id,
            cameras=n,
            cpu_percent=agent.cpu_percent,
            memory_used_mb=agent.memory_used_mb,
            memory_total_mb=agent.memory_total_mb,
            cpu_percent_per_camera=round(agent.cpu_percent / n, 1) if n and agent.cpu_percent is not None else None,
            memory_mb_per_camera=round(agent.memory_used_mb / n, 1) if n and agent.memory_used_mb is not None else None,
            last_seen_at=agent.last_seen_at,
        ))
    return out


@router.get("/ops", response_model=OpsMetricsResponse)
async def ops_metrics(
    days: int = Query(7, ge=1, le=90),
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    since = datetime.now(timezone.utc) - timedelta(days=days)
    return OpsMetricsResponse(
        days=days,
        event_to_alert=await _event_to_alert(db, user, since),
        rules=await _rule_noise(db, user, since),
        boxes=await _box_load(db, user),
    )
