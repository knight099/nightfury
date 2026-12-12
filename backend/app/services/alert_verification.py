"""Second opinion from Gemini before an alert wakes someone up or sounds a siren.

The box escalates to a vision model only when YOLO can't decide, so a
confident YOLO detection reaches alerting on YOLO's word alone. That is fine
for a WhatsApp message and too thin for a 3am phone call or a siren. Before
those channels fire, the event's snapshot (cropped to its boxes) goes to
Gemini once; a "no" suppresses them, anything else lets them through.

Spend: the estimate (ALERT_VERIFY_COST_USD) is reserved against the org/site
budget before the call, then replaced by the provider-reported token cost,
which is also stored per camera (edge_ai_usage, provider "gemini-verify").

Fail-open by design: no snapshot, no budget, no key, a timeout or an
unparseable answer all mean "unverified", and YOLO's verdict stands. A missed
burglary costs more than a false call. The verdict is stored on the event so
a call row and a siren row for the same event share one check.
"""
import asyncio
import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.event import Event

logger = logging.getLogger(__name__)

CONFIRMED, REJECTED, UNVERIFIED = "confirmed", "rejected", "unverified"
VISION_MODEL_PREFIXES = ("gemini", "gpt", "o1", "o3", "o4")
CROP_PADDING = 0.25


def crop_to_boxes(image: bytes, boxes: list) -> bytes:
    """JPEG of the padded union of the event's boxes; the whole frame without boxes."""
    import cv2
    import numpy as np

    frame = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("snapshot is not an image")
    h, w = frame.shape[:2]
    pts = [b for b in boxes or [] if all(k in b for k in ("x1", "y1", "x2", "y2"))]
    if pts:
        x1 = min(b["x1"] for b in pts); y1 = min(b["y1"] for b in pts)
        x2 = max(b["x2"] for b in pts); y2 = max(b["y2"] for b in pts)
        px, py = (x2 - x1) * CROP_PADDING, (y2 - y1) * CROP_PADDING
        x1, y1 = max(int(x1 - px), 0), max(int(y1 - py), 0)
        x2, y2 = min(int(x2 + px), w), min(int(y2 + py), h)
        if x2 > x1 and y2 > y1:
            frame = frame[y1:y2, x1:x2]
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError("could not encode crop")
    return buf.tobytes()


def _prompt(event: Event) -> str:
    return (
        "You are checking a CCTV detection before it phones someone or sounds a siren. "
        f"A detector reported: {event.event_type} ({event.description}). "
        f"Does this image really show a {event.event_type.replace('_', ' ')}? "
        "Shadows, reflections, rain, insects, foliage, posters and headlights are not. "
        'Answer ONLY with JSON: {"real": true|false, "reason": "<one short sentence>"}'
    )


def parse_verdict(text: str) -> tuple[str, str]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    data = json.loads(text)
    real = data.get("real")
    if not isinstance(real, bool):
        raise ValueError("no boolean 'real'")
    return (CONFIRMED if real else REJECTED), str(data.get("reason", ""))[:200]


async def _ask_gemini(event: Event, image: bytes) -> tuple[str, str, int, int]:
    """(verdict, reason, input_tokens, output_tokens)."""
    from google.genai import types  # type: ignore

    from app.services.digest.deps import _gemini_client

    client = _gemini_client()
    response = await asyncio.wait_for(
        client.aio.models.generate_content(
            model=settings.alert_verify_model,
            contents=[
                types.Part.from_bytes(data=image, mime_type="image/jpeg"),
                _prompt(event),
            ],
        ),
        timeout=settings.alert_verify_timeout_seconds,
    )
    meta = getattr(response, "usage_metadata", None)
    tin = int(getattr(meta, "prompt_token_count", 0) or 0)
    tout = int(getattr(meta, "candidates_token_count", 0) or 0)
    return (*parse_verdict(response.text or ""), tin, tout)


async def _charge(event: Event) -> bool:
    """Reserve the estimate; the measured cost replaces it after the call."""
    from app.core.redis import get_redis
    from app.services.ai_spend import spend_tracker

    cost = settings.alert_verify_cost_usd
    return cost <= 0 or await spend_tracker(await get_redis()).try_charge(event.org_id, cost, site_id=event.site_id)


async def _record(db: AsyncSession, event: Event, tin: int, tout: int) -> None:
    from app.models.camera import Camera
    from app.services.ai_spend import record_measured

    camera = await db.get(Camera, event.camera_id)
    if camera is not None and (tin or tout):
        await record_measured(db, camera, "gemini-verify", settings.alert_verify_model, tin, tout,
                              settings.alert_verify_cost_usd)


async def verify_event(db: AsyncSession, event: Event) -> str:
    """confirmed / rejected / unverified, computed once per event and stored."""
    if event.verification:
        return event.verification
    verdict, reason = UNVERIFIED, ""
    if (event.ai_model or "").lower().startswith(VISION_MODEL_PREFIXES):
        verdict, reason = CONFIRMED, "detected by a vision model"
    elif not settings.gemini_api_key:
        reason = "no Gemini key"
    else:
        try:
            from app.services.gcs import fetch_gcs_object

            fetched = await asyncio.to_thread(fetch_gcs_object, event.snapshot_url)
            if fetched is None:
                reason = "snapshot unavailable"
            elif not await _charge(event):
                reason = "AI budget used up"
            else:
                crop = await asyncio.to_thread(crop_to_boxes, fetched[0], event.bounding_boxes)
                verdict, reason, tin, tout = await _ask_gemini(event, crop)
                await _record(db, event, tin, tout)
        except Exception as exc:  # noqa: BLE001 — fail open
            reason = f"check failed: {type(exc).__name__}"
            logger.info("verification for event %s failed: %s", event.id, exc)
    event.verification = verdict
    event.verification_reason = reason
    await db.flush()
    return verdict
