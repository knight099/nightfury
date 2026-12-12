"""Measured vision spend outside the edge heartbeat: the backend's own
Gemini checks and setup runs. Each becomes an edge_ai_usage row (so it shows
per camera on the usage page) and trues up the daily budget against the
estimate charged before the call."""
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.camera import Camera
from app.models.edge_ai_usage import EdgeAIUsage
from app.services.vision_pricing import vision_cost


def spend_tracker(redis):
    from app.services.digest.spend_tracker import SpendTracker

    return SpendTracker(
        redis_client=redis,
        daily_cap_usd=settings.digest_daily_spend_cap_usd,
        site_daily_cap_usd=settings.digest_site_daily_spend_cap_usd or None,
    )


async def record_measured(
    db: AsyncSession,
    camera: Camera,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    estimate_charged: float,
    calls: int = 1,
) -> float:
    """Store the usage row and correct the budget. Returns the measured cost
    (the estimate when the model has no price)."""
    from app.core.redis import get_redis

    cost = vision_cost(model, input_tokens, output_tokens)
    db.add(EdgeAIUsage(
        org_id=camera.org_id,
        site_id=camera.site_id,
        camera_id=camera.id,
        provider=provider[:20],
        model=model[:100],
        calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost or 0.0,
        bucket_at=datetime.now(timezone.utc),
    ))
    if cost is None:
        return estimate_charged
    try:
        await spend_tracker(await get_redis()).adjust(camera.org_id, cost - estimate_charged, camera.site_id)
    except Exception:  # noqa: BLE001 — a budget counter blip must not lose the usage row
        pass
    return cost
