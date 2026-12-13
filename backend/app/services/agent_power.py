"""Power notices from edge boxes: a customer's own PC sleeping or being
switched off is not a failed box, and the dashboard should say which.

The box sends ``{"type": "power", "state": "asleep" | "off" | "awake", "at":
iso, "slept_seconds": n, "slept_from": iso}`` on its control socket
(``agent/internal/power``). "asleep" and "off" are recorded as they arrive;
"awake" (sent on wake, with how long the machine slept) and any heartbeat
set the box back to awake.

Nothing here changes failover: a sleeping box's cameras are unwatched all
the same, so ``fleet_health.sweep`` still marks it offline and relocates
its cameras; only the wording changes.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent

STATES = ("awake", "asleep", "off")
MAX_SLEEP_SECONDS = 400 * 24 * 3600


def _parse(ts) -> datetime | None:
    if not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def record_notice(db: AsyncSession, agent_id: uuid.UUID, data: dict, now: datetime | None = None) -> bool:
    """Apply one power notice. Returns False for a malformed one (ignored)."""
    state = data.get("state")
    if state not in STATES:
        return False
    agent = await db.get(Agent, agent_id)
    if agent is None:
        return False
    now = now or datetime.now(timezone.utc)
    at = _parse(data.get("at"))
    # The box's clock may be off; never store a time in the future.
    at = min(at, now) if at else now
    agent.power_state = state
    agent.power_changed_at = at
    if state == "awake":
        slept = data.get("slept_seconds")
        if isinstance(slept, int) and 0 < slept <= MAX_SLEEP_SECONDS:
            agent.last_sleep_seconds = slept
            agent.last_sleep_from = _parse(data.get("slept_from")) or None
    await db.commit()
    return True


# A heartbeat already in flight when the box said "asleep" must not undo it.
SETTLE_SECONDS = 15


def mark_awake(agent: Agent, now: datetime | None = None) -> None:
    """A heartbeat arrived: whatever the box said before, it is running."""
    now = now or datetime.now(timezone.utc)
    if agent.power_state == "awake":
        return
    changed = agent.power_changed_at
    if changed is not None and (now - changed).total_seconds() < SETTLE_SECONDS:
        return
    agent.power_state = "awake"
    agent.power_changed_at = now


def describe(agent: Agent) -> str | None:
    """Wording for a silent box that said why, or None."""
    if agent.power_state == "asleep":
        return "the computer it runs on went to sleep"
    if agent.power_state == "off":
        return "the agent was stopped (shutdown, restart or service stop)"
    return None
