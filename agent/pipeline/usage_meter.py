"""Per-camera token usage for vision calls, drained into each heartbeat.

Counts what the provider reports (Gemini usage_metadata, OpenAI usage), not
an estimate. Drained on read, so each interval is reported exactly once; a
dropped heartbeat loses that interval rather than double-counting the next.
"""
import threading
from collections import defaultdict


class UsageMeter:
    def __init__(self):
        self._lock = threading.Lock()
        # camera_id -> (provider, model) -> [calls, input_tokens, output_tokens]
        self._buckets: dict[str, dict[tuple[str, str], list[int]]] = defaultdict(dict)

    def record(self, camera_id: str, provider: str, model: str,
               input_tokens: int | None, output_tokens: int | None) -> None:
        with self._lock:
            row = self._buckets[camera_id].setdefault((provider, model), [0, 0, 0])
            row[0] += 1
            row[1] += int(input_tokens or 0)
            row[2] += int(output_tokens or 0)

    def drain(self, camera_id: str) -> list[dict]:
        with self._lock:
            rows = self._buckets.pop(camera_id, {})
        return [
            {"provider": p, "model": m, "calls": c, "input_tokens": i, "output_tokens": o}
            for (p, m), (c, i, o) in rows.items()
        ]
