"""Escalation broker for task agents (same rules as nwpipe's broker.rs).

A rule's `verify` question reaches a cloud model only through here: verdict
cache (same agent, rule, camera, subjects) for VERIFY_CACHE_SECONDS, token
buckets (VERIFY_PER_MINUTE for the box, a quarter of it per agent), the
subjects' crops tiled into one grid image plus the whole frame, the vision
router's provider cascade, and metering into the camera's usage. "no" drops
the event; anything but "yes"/"no" keeps it marked unverified.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


class TokenBucket:
    def __init__(self, per_minute: float, now: float):
        self.capacity = max(per_minute, 1.0)
        self.per_sec = per_minute / 60.0
        self.tokens = self.capacity
        self.at = now

    def take(self, now: float) -> bool:
        self.tokens = min(self.capacity, self.tokens + max(0.0, now - self.at) * self.per_sec)
        self.at = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


@dataclass
class Verdict:
    answer: str
    reason: str = ""
    provider: str | None = None
    model: str | None = None
    cached: bool = False

    @staticmethod
    def unverified(why: str) -> "Verdict":
        return Verdict("unverified", why)

    @property
    def rejects(self) -> bool:
        return self.answer == "no"

    def to_json(self) -> dict:
        return {"answer": self.answer, "reason": self.reason, "provider": self.provider, "model": self.model, "cached": self.cached}


def cache_key(agent: str, rule: str, camera: str, tracks: list[int]) -> str:
    return f"{agent}|{rule}|{camera}|{sorted(tracks)}"


def prompt(question: str, agent: str, rule: str, n_crops: int) -> str:
    q = "".join(c for c in question if c.isprintable())[:500]
    first = (
        "Image 1 shows the people or objects that triggered the alert, cropped. Image 2 is the whole camera view."
        if n_crops > 0 else "The image is the whole camera view."
    )
    return (
        "You are checking an automated CCTV alert before anyone is notified.\n"
        f'Alert: task agent "{agent}", rule "{rule}".\n{first}\n'
        f"Question: {q}\n"
        'Answer only with JSON: {"answer": "yes" | "no" | "unsure", "reason": "at most 15 words"}. '
        'Say "yes" only if the images clearly show it, "no" only if they clearly do not.'
    )


def parse_verdict(text: str) -> tuple[str, str]:
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b <= a:
        return "unsure", ""
    try:
        v = json.loads(text[a:b + 1])
    except ValueError:
        return "unsure", ""
    ans = str(v.get("answer", "")).strip().lower()
    reason = "".join(c for c in str(v.get("reason", "")) if c.isprintable())[:200]
    return (ans if ans in ("yes", "no") else "unsure"), reason


def padded(b, w: int, h: int):
    x1, y1, x2, y2 = b
    bw, bh = x2 - x1, y2 - y1
    r = (max(0, int(x1 - bw * 0.2)), max(0, int(y1 - bh * 0.2)), min(w, int(np.ceil(x2 + bw * 0.2))), min(h, int(np.ceil(y2 + bh * 0.2))))
    return r if r[2] >= r[0] + 4 and r[3] >= r[1] + 4 else None


def grid(frame: np.ndarray, regions: list, cell: int = 256) -> np.ndarray | None:
    regions = regions[:4]
    if not regions:
        return None
    cols = 1 if len(regions) == 1 else 2
    rows = (len(regions) + cols - 1) // cols
    out = np.zeros((rows * cell, cols * cell, 3), dtype=np.uint8)
    for i, (x1, y1, x2, y2) in enumerate(regions):
        crop = frame[y1:y2, x1:x2]
        s = min(cell / crop.shape[1], cell / crop.shape[0])
        nw, nh = max(1, int(crop.shape[1] * s)), max(1, int(crop.shape[0] * s))
        small = cv2.resize(crop, (nw, nh), interpolation=cv2.INTER_LINEAR)
        ox, oy = (i % cols) * cell + (cell - nw) // 2, (i // cols) * cell + (cell - nh) // 2
        out[oy:oy + nh, ox:ox + nw] = small
    return out


class Broker:
    def __init__(self, per_minute: float | None = None, cache_seconds: float | None = None):
        self.per_minute = per_minute if per_minute is not None else _f("VERIFY_PER_MINUTE", 6.0)
        self.cache_seconds = cache_seconds if cache_seconds is not None else _f("VERIFY_CACHE_SECONDS", 120.0)
        self._lock = threading.Lock()
        self._box: TokenBucket | None = None
        self._agents: dict[str, TokenBucket] = {}
        self._cache: dict[str, tuple[float, Verdict]] = {}
        self.stats = {"asked": 0, "cached": 0, "throttled": 0, "rejected": 0, "failed": 0}

    def gate(self, key: str, agent: str, now: float) -> Verdict | str:
        """A cached Verdict, "throttled", or "ask"."""
        with self._lock:
            self._cache = {k: v for k, v in self._cache.items() if now - v[0] < self.cache_seconds}
            if key in self._cache:
                self.stats["cached"] += 1
                v = self._cache[key][1]
                return Verdict(v.answer, v.reason, v.provider, v.model, cached=True)
            per_agent = max(self.per_minute / 4.0, 1.0)
            ok = self._agents.setdefault(agent, TokenBucket(per_agent, now)).take(now)
            if ok:
                if self._box is None:
                    self._box = TokenBucket(self.per_minute, now)
                ok = self._box.take(now)
            if not ok:
                self.stats["throttled"] += 1
                return "throttled"
            self.stats["asked"] += 1
            return "ask"

    def remember(self, key: str, v: Verdict, now: float) -> None:
        with self._lock:
            if v.answer in ("yes", "no"):
                self._cache[key] = (now, v)
            if v.answer == "no":
                self.stats["rejected"] += 1
            elif v.answer != "yes":
                self.stats["failed"] += 1

    async def verify(self, router, camera_id: str, agent_id: str, emission: dict, question: str,
                     frame: np.ndarray, boxes: list) -> Verdict:
        key = cache_key(agent_id, emission["rule_id"], camera_id, emission.get("track_ids") or [])
        g = self.gate(key, agent_id, time.time())
        if isinstance(g, Verdict):
            return g
        if g == "throttled":
            return Verdict.unverified("throttled on this box")
        h, w = frame.shape[:2]
        regions = [r for r in (padded(b, w, h) for b in boxes) if r is not None]
        images = []
        tile = grid(frame, regions)
        if tile is not None:
            images.append(cv2.imencode(".jpg", tile, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes())
        images.append(cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])[1].tobytes())
        usage: dict = {}
        try:
            text = await router.generate_text_with_images(
                prompt(question, emission["agent"], emission["rule_id"], len(images) - 1), images, usage_out=usage
            )
            ans, reason = parse_verdict(text)
            model = usage.get("model")
            provider = "openai" if model and str(model).startswith(("gpt", "o1", "o3", "o4")) else ("gemini" if model else None)
            v = Verdict(ans, reason, provider, model)
        except Exception:  # noqa: BLE001
            v = Verdict.unverified("no vision provider answered")
        if usage.get("model") and getattr(router, "usage", None) is not None:
            router.usage.record(camera_id, v.provider or "gemini", usage["model"],
                                usage.get("input_tokens"), usage.get("output_tokens"))
        self.remember(key, v, time.time())
        return v


_shared: Broker | None = None


def shared_broker() -> Broker:
    global _shared
    if _shared is None:
        _shared = Broker()
    return _shared
