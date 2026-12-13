"""Segment recorder (same as nwpipe's recorder.rs): rolling, bounded,
stream-copied MPEG-TS segments kept ON THE BOX so a task agent's rule can ask
for a longer clip than the frame ring holds. Never uploaded; only the event
clip cut from it goes through the outbox.

SEGMENT_RECORDER = demand (default) | on | off; SEGMENT_SECONDS,
SEGMENT_KEEP_MINUTES, SEGMENT_MAX_MB.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path


def list_segments(d: Path) -> list[tuple[int, Path]]:
    out = []
    try:
        for p in d.iterdir():
            if p.suffix == ".ts" and p.stem.isdigit():
                out.append((int(p.stem), p))
    except FileNotFoundError:
        return []
    return sorted(out)


def covering(segs, start: float, end: float, seg: int):
    return [s for s in segs if s[0] <= end and s[0] + seg >= start]


def prune_plan(segs: list[tuple[int, Path, int]], now: float, keep_seconds: float, max_bytes: int) -> list[Path]:
    out, total = [], sum(s[2] for s in segs)
    for i, (start, p, size) in enumerate(segs):
        if i + 1 == len(segs):
            break
        if now - start > keep_seconds or total > max_bytes:
            out.append(p)
            total -= size
    return out


def record_args(url: str, d: Path, seg: int) -> list[str]:
    return ["-hide_banner", "-loglevel", "error", "-nostdin", "-rtsp_transport", "tcp", "-i", url, "-map", "0:v:0",
            "-c", "copy", "-f", "segment", "-segment_time", str(seg), "-segment_format", "mpegts",
            "-reset_timestamps", "1", "-strftime", "1", str(d / "%s.ts")]


class Recorder:
    def __init__(self, state_dir: str, camera_id: str, ffmpeg: str = "ffmpeg", seg: int = 10,
                 keep_minutes: float = 10.0, max_mb: int = 512):
        safe = re.sub(r"[^A-Za-z0-9-]", "", camera_id)
        self.dir = Path(state_dir) / "segments" / safe
        self.ffmpeg = ffmpeg
        self.segment_seconds = max(2, min(60, int(seg)))
        self.keep_seconds = max(60.0, min(86400.0, keep_minutes * 60.0))
        self.max_bytes = max(16, int(max_mb)) * 1024 * 1024
        self._proc: subprocess.Popen | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def ensure(self, url: str) -> None:
        if self.running:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            self._proc = subprocess.Popen([self.ffmpeg, *record_args(url, self.dir, self.segment_seconds)],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self._proc = None

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.kill()
            self._proc = None

    def clear(self) -> None:
        self.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def prune(self, now: float) -> None:
        segs = []
        for s, p in list_segments(self.dir):
            try:
                segs.append((s, p, p.stat().st_size))
            except OSError:
                pass
        for p in prune_plan(segs, now, self.keep_seconds, self.max_bytes):
            p.unlink(missing_ok=True)

    async def cut(self, start: float, end: float) -> bytes | None:
        segs = covering(list_segments(self.dir), start, end, self.segment_seconds)
        if not segs:
            return None
        tmp = Path(tempfile.gettempdir()) / f"seg-{uuid.uuid4()}"
        tmp.mkdir()
        try:
            lst = tmp / "list.txt"
            lst.write_text("".join("file '{}'\n".format(str(p).replace("'", "'\\''")) for _, p in segs))
            out = tmp / "clip.mp4"
            proc = await asyncio.create_subprocess_exec(
                self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                "-i", str(lst), "-ss", f"{max(0.0, start - segs[0][0]):.2f}", "-t", f"{max(1.0, end - start):.2f}",
                "-c", "copy", "-movflags", "+faststart", str(out),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await proc.wait()
            data = out.read_bytes() if proc.returncode == 0 and out.exists() else b""
            return data or None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def mode() -> str:
    return os.environ.get("SEGMENT_RECORDER", "demand").strip().lower()
