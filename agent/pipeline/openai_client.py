"""OpenAI (ChatGPT) vision client with the same interface as GeminiClient.

Edge box (device token present): the frame is sent to the backend's
/api/edge/vision/openai, which holds the OpenAI key. OpenAI has no
short-lived token like the Vertex broker, and policy is no static secrets
on customer hardware, so the key is never read from the environment here.

Worker-VM mode (no device token): calls OpenAI directly with OPENAI_API_KEY.
"""

import asyncio
import base64
import logging
import time

import httpx

from config import config
from gemini_client import parse_events
from models import CameraConfig, DetectedEvent
from prompt_builder import PromptBuilder

logger = logging.getLogger(__name__)


class OpenAIUnavailable(Exception):
    pass


class OpenAIVisionClient:
    name = "openai"

    def __init__(self, api_client: "ApiClient"):
        self.api_client = api_client
        self.prompt_builder = PromptBuilder()
        self.semaphore = asyncio.Semaphore(config.gemini_max_concurrent)
        self.failure_count = 0
        self.circuit_open_until: float = 0
        self.total_calls = 0
        self.total_errors = 0
        self.last_failed = False
        self.usage = None  # set by VisionRouter

    @property
    def via_backend(self) -> bool:
        return bool(config.device_token)

    def configured(self) -> bool:
        if self.via_backend:
            return True
        if config.openai_api_key:
            return True
        return False

    def available(self) -> bool:
        return self.configured() and time.time() >= self.circuit_open_until

    async def _complete(self, prompt: str, images: list[bytes], json_mode: bool) -> str:
        text, _ = await self._complete_with_usage(prompt, images, json_mode)
        return text

    async def _complete_with_usage(self, prompt: str, images: list[bytes], json_mode: bool) -> tuple[str, dict]:
        if self.via_backend:
            resp = await self.api_client.client.post(
                "/api/edge/vision/openai",
                json={
                    "prompt": prompt,
                    "images": [base64.b64encode(i).decode() for i in images],
                    "json_mode": json_mode,
                },
                timeout=config.openai_timeout_seconds + 5,
            )
            if resp.status_code != 200:
                raise OpenAIUnavailable(f"backend returned {resp.status_code}")
            body = resp.json()
            return body.get("text") or "", body.get("usage") or {}

        if not config.openai_api_key:
            raise OpenAIUnavailable("OPENAI_API_KEY not set")
        content: list[dict] = [{"type": "text", "text": prompt}]
        for img in images:
            content.append({
                "type": "image_url",
                "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(img).decode()},
            })
        body: dict = {"model": config.openai_vision_model, "messages": [{"role": "user", "content": content}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        async with httpx.AsyncClient(timeout=config.openai_timeout_seconds) as client:
            resp = await client.post(
                f"{config.openai_base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {config.openai_api_key}"},
                json=body,
            )
        if resp.status_code != 200:
            raise OpenAIUnavailable(f"OpenAI returned {resp.status_code}")
        data = resp.json()
        return data["choices"][0]["message"]["content"] or "", data.get("usage") or {}

    async def analyze_frame(self, frame_jpeg: bytes, camera_config: CameraConfig) -> list[DetectedEvent]:
        self.last_failed = True
        if not self.available():
            return []
        prompt = self.prompt_builder.build(camera_config)
        async with self.semaphore:
            self.total_calls += 1
            try:
                text, usage = await asyncio.wait_for(
                    self._complete_with_usage(prompt, [frame_jpeg], json_mode=True),
                    timeout=config.openai_timeout_seconds + 10,
                )
            except Exception as e:  # noqa: BLE001
                logger.error(f"[{camera_config.name}] OpenAI vision error: {e}")
                self._record_failure()
                return []
        self.failure_count = 0
        self.last_failed = False
        if self.usage is not None:
            self.usage.record(
                camera_config.camera_id, "openai", config.openai_vision_model,
                usage.get("prompt_tokens"), usage.get("completion_tokens"),
            )
        return parse_events(text, camera_config, config.openai_vision_model)

    async def generate_text_with_images(self, prompt: str, images: list[bytes],
                                        usage_out: dict | None = None) -> str:
        """Setup-time scene analysis. Bypasses the breaker; raises on error."""
        text, usage = await self._complete_with_usage(prompt, images, json_mode=False)
        if usage_out is not None:
            usage_out["model"] = config.openai_vision_model
            usage_out["calls"] = usage_out.get("calls", 0) + 1
            usage_out["input_tokens"] = usage_out.get("input_tokens", 0) + int(usage.get("prompt_tokens") or 0)
            usage_out["output_tokens"] = usage_out.get("output_tokens", 0) + int(usage.get("completion_tokens") or 0)
        return text

    def _record_failure(self):
        self.failure_count += 1
        self.total_errors += 1
        if self.failure_count > 10:
            self.circuit_open_until = time.time() + 30
            self.failure_count = 0
            logger.warning("Circuit breaker OPEN — pausing OpenAI calls for 30s")

    @property
    def stats(self) -> dict:
        return {
            "total_calls": self.total_calls,
            "total_errors": self.total_errors,
            "circuit_open": time.time() < self.circuit_open_until,
        }
