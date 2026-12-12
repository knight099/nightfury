from datetime import datetime, time, timezone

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

        # These fields belong to the server, never to the ingest payload.
        extra = dict(event.metadata_extra or {})
        extra.pop("incident_of", None)
        extra.pop("grouped_rules", None)
        grouped = {}
        fired = False
        for rule in rules:
            if not self._matches(rule, event):
                continue

            # Only a matching rule can claim an incident. A higher severity
            # opens a new actionable event even during the rule's cooldown.
            parent = await self._claim(redis_client, rule, event)
            if parent:
                grouped[str(rule.id)] = parent
                continue
            fired = True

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

        if grouped:
            extra["grouped_rules"] = list(grouped)
            if not fired:
                extra["incident_of"] = next(iter(grouped.values()))
        event.metadata_extra = extra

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

    async def _claim(self, redis_client, rule: AlertRule, event: Event) -> str | None:
        # Compare and update both windows atomically across ingest workers.
        # Keep the rule mode separate so silent testing never blocks go-live.
        scope = f"{rule.id}:{rule.mode}"
        return await redis_client.eval(
            _CLAIM, 2,
            f"{self._incident_key(event)}:{scope}",
            f"cooldown:{scope}:{event.camera_id}:{event.event_type}",
            SEVERITY_ORDER.get(event.severity, 0), str(event.id),
            settings.incident_window_seconds or 0, rule.cooldown_seconds or 0,
        )


_CLAIM = """
local level = tonumber(ARGV[1])
for i = 1, 2 do
    if tonumber(ARGV[i+2]) > 0 then
        local old = redis.call('GET', KEYS[i])
        if old and tonumber(string.sub(old, 1, 1)) >= level then
            return string.sub(old, 3)
        end
    end
end
for i = 1, 2 do
    local ttl = tonumber(ARGV[i+2])
    if ttl > 0 then
        redis.call('SET', KEYS[i], ARGV[1] .. ':' .. ARGV[2], 'EX', ttl)
    end
end
return nil
"""


alert_service = AlertService()
