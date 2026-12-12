"""OpenAI (ChatGPT) vision calls made on behalf of edge boxes.

OpenAI has no short-lived, scope-limited token for chat completions, so the
key stays on the backend and edge boxes send the motion-gated JPEG frames
here instead. Only the frames the pipeline already decided to escalate cross
the network (the same frames that would otherwise go to Gemini), never a
continuous stream.
"""

import base64
import logging
from datetime import datetime, timezone

import httpx

from app.config import settings
from app.core.redis import get_redis

logger = logging.getLogger(__name__)

MAX_IMAGES = 10
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_PROMPT_CHARS = 20_000


class OpenAIUnavailable(Exception):
    """No key configured, or the upstream call failed."""


class OpenAIQuotaExceeded(Exception):
    """The calling edge box used up its daily allowance."""


def decode_images(images_b64: list[str]) -> list[bytes]:
    if not images_b64 or len(images_b64) > MAX_IMAGES:
        raise ValueError(f"send between 1 and {MAX_IMAGES} images")
    out = []
    for item in images_b64:
        try:
            raw = base64.b64decode(item, validate=True)
        except Exception as exc:
            raise ValueError("images must be base64-encoded JPEG") from exc
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("image too large")
        if not raw.startswith(b"\xff\xd8"):
            raise ValueError("images must be JPEG")
        out.append(raw)
    return out


async def charge_agent(agent_id: str) -> None:
    """Count one call against the box's daily allowance; raise when spent."""
    cap = settings.openai_edge_daily_cap_per_agent
    if cap <= 0:
        return
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    key = f"openai_vision:{agent_id}:{day}"
    redis = await get_redis()
    used = await redis.incr(key)
    if used == 1:
        await redis.expire(key, 26 * 3600)
    if used > cap:
        raise OpenAIQuotaExceeded()


async def complete(prompt: str, images: list[bytes], json_mode: bool) -> tuple[str, dict]:
    """One chat-completions call with images. Returns (text, usage)."""
    if not settings.openai_api_key:
        raise OpenAIUnavailable("OPENAI_API_KEY not configured")
    content: list[dict] = [{"type": "text", "text": prompt}]
    for img in images:
        b64 = base64.b64encode(img).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    body: dict = {
        "model": settings.openai_vision_model,
        "messages": [{"role": "user", "content": content}],
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    try:
        async with httpx.AsyncClient(timeout=settings.openai_timeout_seconds) as client:
            resp = await client.post(
                f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json=body,
            )
    except httpx.HTTPError as exc:
        raise OpenAIUnavailable(f"OpenAI request failed: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        logger.warning("OpenAI vision call returned %s", resp.status_code)
        raise OpenAIUnavailable(f"OpenAI returned {resp.status_code}")
    data = resp.json()
    try:
        text = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        raise OpenAIUnavailable("unexpected OpenAI response shape") from exc
    return text, data.get("usage") or {}
