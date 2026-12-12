from datetime import datetime, time, timezone

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.redis import get_redis
from app.models.alert_history import AlertHistory
from app.models.alert_rule import AlertRule
from app.models.event import Event


SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class AlertService:
    async def evaluate_event(self, event: Event, db: AsyncSession) -> int:
        result = await db.execute(
            select(AlertRule).where(
                AlertRule.org_id == event.org_id,
                AlertRule.enabled == True,
                AlertRule.deleted_at.is_(None),
            )
        )
        rules = result.scalars().all()
        triggered_count = 0

        redis_client = await get_redis()

        # Incident grouping: a person walking past three cameras in one zone,
        # or a detector firing every second, is one incident and one alert.
        # Follow-up events are kept (they are evidence) but tagged with the
        # incident's first event and never alert or escalate on their own.
        first = await self._join_incident(redis_client, event)
        if first is not None:
            extra = dict(event.metadata_extra or {})
            extra["incident_of"] = first
            event.metadata_extra = extra
            await db.flush()
            return 0

        for rule in rules:
            if not self._matches(rule, event):
                continue

            if await self._is_in_cooldown(redis_client, rule, event):
                continue

            # Shadow rules record what they would have sent and stop there:
            # the dispatcher only drains "queued", escalation skips them.
            status = "shadow" if rule.mode == "shadow" else "queued"
            # Enqueue only. Delivery (with retry) happens in
            # services/action_dispatcher, outside this request, so a slow or
            # failing provider can neither delay ingestion nor lose the alert.
            for contact in rule.notify_contacts:
                db.add(
                    AlertHistory(
                        org_id=event.org_id,
                        rule_id=rule.id,
                        event_id=event.id,
                        channel=contact["type"],
                        recipient=contact["value"],
                        status=status,
                    )
                )
                if status == "queued":
                    triggered_count += 1

            await self._set_cooldown(redis_client, rule, event)

        await db.flush()
        return triggered_count

    def _matches(self, rule: AlertRule, event: Event) -> bool:
        # NULL site_id means "all sites" — the pre-multi-site behaviour every
        # existing rule relies on.
        if rule.site_id is not None and event.site_id != rule.site_id:
            return False

        if rule.event_types and event.event_type not in rule.event_types:
            return False

        if SEVERITY_ORDER.get(event.severity, 0) < SEVERITY_ORDER.get(rule.min_severity, 0):
            return False

        if rule.cameras and event.camera_id not in rule.cameras:
            return False

        if rule.time_window:
            if not self._in_time_window(event.timestamp, rule.time_window):
                return False

        if rule.zones:
            event_zone = event.metadata_extra.get("zone") if event.metadata_extra else None
            if event_zone and event_zone not in rule.zones:
                return False

        return True

    def _in_time_window(self, event_time: datetime, window: dict) -> bool:
        start_str = window.get("start", "00:00")
        end_str = window.get("end", "23:59")
        days = window.get("days", [])

        day_name = event_time.strftime("%a").lower()
        if days and day_name not in days:
            return False

        start = time(*map(int, start_str.split(":")))
        end = time(*map(int, end_str.split(":")))
        event_t = event_time.time()

        if start <= end:
            return start <= event_t <= end
        else:  # overnight window (e.g., 22:00 - 06:00)
            return event_t >= start or event_t <= end

    @staticmethod
    def _incident_key(event: Event) -> str:
        zone = (event.metadata_extra or {}).get("zone") if event.metadata_extra else None
        where = f"zone:{zone}" if zone else f"camera:{event.camera_id}"
        return f"incident:{event.org_id}:{event.site_id}:{where}:{event.event_type}"

    async def _join_incident(self, redis_client: aioredis.Redis, event: Event) -> str | None:
        """Start a new incident (returns None) or return the open incident's first event id."""
        window = settings.incident_window_seconds
        if not window or window <= 0:
            return None
        key = self._incident_key(event)
        started = await redis_client.set(key, str(event.id), ex=window, nx=True)
        if started:
            return None
        first = await redis_client.get(key)
        return first if first and first != str(event.id) else None

    async def _is_in_cooldown(self, redis_client: aioredis.Redis, rule: AlertRule, event: Event) -> bool:
        key = f"cooldown:{rule.id}:{event.camera_id}:{event.event_type}"
        return await redis_client.exists(key)

    async def _set_cooldown(self, redis_client: aioredis.Redis, rule: AlertRule, event: Event):
        # 0 (or negative) means "no cooldown"; Redis rejects a 0 TTL outright,
        # which used to abort evaluation for every rule after this one.
        if not rule.cooldown_seconds or rule.cooldown_seconds <= 0:
            return
        key = f"cooldown:{rule.id}:{event.camera_id}:{event.event_type}"
        await redis_client.setex(key, rule.cooldown_seconds, "1")


alert_service = AlertService()
