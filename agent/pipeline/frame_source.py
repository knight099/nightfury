"""Where the camera worker gets its sampled frames from.

Every decoded frame (``max_decode_fps``, 10 a second) has to be read, kept
for clips, checked for motion and offered to the sampler; only the sampled
frames (1-5 a second) go on to YOLO and the vision models. Two ways to run
that per-frame part:

* ``RustFrameSource``: the ``nwframe`` extension (``nwframe/``, Rust) does all
  of it on its own thread per camera and hands Python only sampled frames.
  Clip frames are kept as YUV 4:2:0 (half the raw size, ~1.5 ms a frame,
  what the H.264 encoder takes) or, with ``CLIP_FORMAT=jpeg``, as JPEG
  (~1/15 of raw, but ~7 ms a frame), and only for the clip window rather than
  ``ring_buffer_seconds``.
* ``PythonFrameSource``: the original loop, every frame through Python
  (``motion_detector.py``, ``frame_sampler.py``, ``ring_buffer.py``).

``FRAME_LOOP`` picks: ``auto`` (Rust when the module is installed), ``rust``
or ``python``.
"""
from __future__ import annotations

import asyncio
import sys
import logging
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from config import config
from frame_sampler import FrameSampler
from motion_detector import MotionDetector
from ring_buffer import RingBuffer

logger = logging.getLogger(__name__)

try:  # the compiled extension; absent on a box without the wheel
    import nwframe  # type: ignore
except ImportError:  # pragma: no cover - depends on the build
    nwframe = None

CLIP_SECONDS = 5  # event_packager cuts 5 s before the event


def _pipe_source(pipe) -> int:
    """What nwframe.FrameLoop reads: the fd on Unix, the OS handle on Windows."""
    if sys.platform == "win32":
        import msvcrt
        return msvcrt.get_osfhandle(pipe.fileno())
    return pipe.fileno()


def _reader() -> ThreadPoolExecutor:
    """One thread per camera for the blocking wait on its next frame/sample.

    asyncio.to_thread would put that wait (up to a second, all the time) on
    the shared default executor (cpu + 4 threads), where with several
    cameras it starves the YOLO / encode calls that need those threads.
    """
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="nw-frames")


def rust_available() -> bool:
    return nwframe is not None


def choose(mode: str | None = None) -> str:
    mode = (mode or config.frame_loop).lower()
    if mode == "rust" and nwframe is None:
        logger.warning("FRAME_LOOP=rust but the nwframe module is not installed; using the Python loop")
        return "python"
    if mode == "auto":
        return "rust" if nwframe is not None else "python"
    return "python" if mode != "rust" else "rust"


class PythonFrameSource:
    kind = "python"

    def __init__(self, stream, idle_fps: float, active_fps: float):
        self.stream = stream
        self.ring_buffer = RingBuffer()
        self.motion_detector = MotionDetector()
        self.frame_sampler = FrameSampler(idle_fps=idle_fps, active_fps=active_fps)
        self.frames_processed = 0
        self.last_frame: np.ndarray | None = None
        self._reader = _reader()

    def restart(self) -> None:
        """After a reconnect: the motion reference is from another stream."""
        self.motion_detector.reset()

    async def next_sample(self) -> np.ndarray | None:
        """The next frame the sampler keeps; None when the stream ended."""
        while True:
            frame = await asyncio.get_running_loop().run_in_executor(self._reader, self.stream.read_frame)
            if frame is None:
                return None
            self.frames_processed += 1
            self.last_frame = frame
            self.ring_buffer.add(frame)
            has_motion, _ = self.motion_detector.detect(frame)
            if self.frame_sampler.should_sample(frame, has_motion):
                return frame

    def latest(self) -> tuple[object, np.ndarray] | None:
        return None if self.last_frame is None else (id(self.last_frame), self.last_frame)

    def set_load_factor(self, factor: float) -> None:
        self.frame_sampler.load_factor = factor

    def set_rates(self, idle_fps: float, active_fps: float) -> None:
        self.frame_sampler.idle_fps = idle_fps
        self.frame_sampler.active_fps = max(active_fps, idle_fps)

    @property
    def sampler_state(self) -> str:
        return self.frame_sampler.state

    def close(self) -> None:
        self._reader.shutdown(wait=False)


class RustClipBuffer:
    """What ``EventPackager`` needs from the clip buffer, backed by ``nwframe``."""

    def __init__(self, source: "RustFrameSource"):
        self._source = source

    def get_clip_input(self, seconds_before: float = 5.0) -> tuple[list[str], bytes, int]:
        """FFmpeg input arguments, the frames' bytes, and how many frames."""
        loop = self._source.loop
        if loop is None:
            return [], b"", 0
        frames = loop.window(seconds_before)
        if loop.clip_format == "jpeg":
            args = ["-f", "image2pipe", "-c:v", "mjpeg"]
        else:
            args = ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{config.frame_width}x{config.frame_height}"]
        return args + ["-r", str(config.max_decode_fps)], b"".join(frames), len(frames)

    @property
    def duration_seconds(self) -> float:
        loop = self._source.loop
        return loop.buffer_duration if loop is not None else 0.0

    def __len__(self) -> int:
        loop = self._source.loop
        return loop.stats()["ring_frames"] if loop is not None else 0


class RustFrameSource:
    kind = "rust"

    def __init__(self, stream, idle_fps: float, active_fps: float):
        self.stream = stream
        self.idle_fps, self.active_fps = idle_fps, active_fps
        self.loop = None
        self._frames_before = 0  # frames of loops replaced by a reconnect
        self._load_factor = 1.0
        self.ring_buffer = RustClipBuffer(self)
        self._reader = _reader()

    def _open(self) -> None:
        proc = self.stream.process
        if proc is None or proc.stdout is None:
            raise RuntimeError("stream not started")
        self.loop = nwframe.FrameLoop(
            _pipe_source(proc.stdout), config.frame_width, config.frame_height,
            ring_frames=(CLIP_SECONDS + 1) * config.max_decode_fps,
            jpeg_quality=config.clip_jpeg_quality,
            motion_threshold=config.motion_threshold, pixel_threshold=config.motion_pixel_threshold,
            idle_fps=self.idle_fps, active_fps=self.active_fps,
            no_motion_timeout=config.no_motion_timeout, clip_format=config.clip_format,
        )
        self.loop.set_load_factor(self._load_factor)
        if getattr(self, "_rates", None) and hasattr(self.loop, "set_rates"):
            self.loop.set_rates(*self._rates)

    def restart(self) -> None:
        if self.loop is not None:
            self._frames_before += self.loop.stats()["frames"]
            self.loop.close()
        self.loop = None

    async def next_sample(self) -> np.ndarray | None:
        if self.loop is None:
            self._open()
        while True:
            got = await asyncio.get_running_loop().run_in_executor(self._reader, self.loop.next_sample, 1.0)
            if got is not None:
                return got[0]
            if self.loop.eof:
                return None

    @property
    def frames_processed(self) -> int:
        return self._frames_before + (self.loop.stats()["frames"] if self.loop is not None else 0)

    @property
    def last_frame(self) -> np.ndarray | None:
        got = self.latest()
        return None if got is None else got[1]

    def latest(self) -> tuple[object, np.ndarray] | None:
        return self.loop.latest() if self.loop is not None else None

    def set_load_factor(self, factor: float) -> None:
        self._load_factor = factor
        if self.loop is not None:
            self.loop.set_load_factor(factor)

    def set_rates(self, idle_fps: float, active_fps: float) -> None:
        self._rates = (idle_fps, active_fps)
        if self.loop is not None and hasattr(self.loop, "set_rates"):
            self.loop.set_rates(idle_fps, active_fps)

    @property
    def sampler_state(self) -> str:
        if self.loop is None:
            return FrameSampler.STATE_IDLE
        return FrameSampler.STATE_ACTIVE if self.loop.stats()["active"] else FrameSampler.STATE_IDLE

    def stats(self) -> dict:
        return self.loop.stats() if self.loop is not None else {}

    def close(self) -> None:
        if self.loop is not None:
            self.loop.close()
        self._reader.shutdown(wait=False)


def make_source(stream, idle_fps: float, active_fps: float, mode: str | None = None):
    cls = RustFrameSource if choose(mode) == "rust" else PythonFrameSource
    return cls(stream, idle_fps, active_fps)
