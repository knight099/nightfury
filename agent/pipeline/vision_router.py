"""Pick a vision provider (Gemini, OpenAI) per call, falling back in order.

Drop-in for GeminiClient: same analyze_frame / generate_text_with_images /
stats surface, so camera_worker, scene_analyzer and supervisor need no
provider knowledge. Order comes from VISION_PROVIDERS (default
"gemini,openai"). The next provider is tried only when the previous one
could not answer, never because it answered "no events" — otherwise a quiet
scene would always cost two calls.
"""

import logging

from config import config
from gemini_client import GeminiClient
from models import CameraConfig, DetectedEvent
from openai_client import OpenAIVisionClient
from usage_meter import UsageMeter

logger = logging.getLogger(__name__)

_FACTORIES = {"gemini": GeminiClient, "openai": OpenAIVisionClient}


class VisionRouter:
    def __init__(self, api_client: "ApiClient", order: str | None = None):
        names = [n.strip().lower() for n in (order or config.vision_providers).split(",") if n.strip()]
        self.providers = []
        for n in names:
            factory = _FACTORIES.get(n)
            if factory is None:
                logger.warning("unknown vision provider %r ignored", n)
                continue
            self.providers.append((n, factory(api_client)))
        if not self.providers:
            self.providers.append(("gemini", GeminiClient(api_client)))
        self.usage = UsageMeter()
        for _, p in self.providers:
            p.usage = self.usage
        self.last_provider: str | None = None
        self.fallbacks = 0

    async def analyze_frame(self, frame_jpeg: bytes, camera_config: CameraConfig) -> list[DetectedEvent]:
        tried_any = False
        for name, p in self.providers:
            if not p.available():
                continue
            if tried_any:
                self.fallbacks += 1
                logger.info(f"[{camera_config.name}] falling back to {name}")
            tried_any = True
            events = await p.analyze_frame(frame_jpeg, camera_config)
            if not p.last_failed:
                self.last_provider = name
                return events
        return []

    async def generate_text_with_images(self, prompt: str, images: list[bytes],
                                        usage_out: dict | None = None) -> str:
        last_exc: Exception | None = None
        for name, p in self.providers:
            if name == "openai" and not p.configured():
                continue
            try:
                return await p.generate_text_with_images(prompt, images, usage_out=usage_out)
            except Exception as e:  # noqa: BLE001
                logger.warning("scene analysis via %s failed: %s", name, e)
                last_exc = e
        raise last_exc or RuntimeError("no vision provider configured")

    def drain_usage(self, camera_id: str) -> list[dict]:
        return self.usage.drain(camera_id)

    @property
    def stats(self) -> dict:
        return {
            "providers": {n: p.stats for n, p in self.providers},
            "last_provider": self.last_provider,
            "fallbacks": self.fallbacks,
        }
