import asyncio
import logging
import re
import subprocess
import numpy as np

import hw_decode
from config import config
from models import CameraConfig

logger = logging.getLogger(__name__)


_SUBSTREAM_RULES = [
    # Hikvision / HiLook / many OEMs: channel 101 = main, 102 = sub.
    (re.compile(r"(/Streaming/[Cc]hannels/\d*?)01(?=$|[/?])"), r"\g<1>02"),
    # Dahua / CP Plus / Amcrest / Lorex: subtype=0 main, subtype=1 sub.
    (re.compile(r"([?&]subtype=)0(?=$|&)"), r"\g<1>1"),
    # Uniview: /media/video1 main, /media/video2 sub.
    (re.compile(r"(/media/video)1(?=$|[/?])"), r"\g<1>2"),
]


def substream_url(url: str | None) -> str | None:
    """Best-guess low-resolution sub-stream URL for a main-stream RTSP URL.

    NVRs publish a small second stream per channel; decoding it instead of a
    4MP/8MP main stream is most of the CPU on an edge box. Returns None when
    the URL pattern isn't recognised (the main stream is used).
    """
    if not url:
        return None
    for pattern, repl in _SUBSTREAM_RULES:
        guess, n = pattern.subn(repl, url, count=1)
        if n and guess != url:
            return guess
    return None


class StreamIngest:
    """Manages FFmpeg subprocess for decoding camera stream into raw frames."""

    def __init__(self, camera_config: CameraConfig):
        self.config = camera_config
        self.process: subprocess.Popen | None = None
        self.reconnect_attempts = 0
        self.max_reconnects = 5
        self.frame_size = config.frame_width * config.frame_height * 3
        self._running = False
        self._stop_event: asyncio.Event = asyncio.Event()
        # Decode the NVR sub-stream when we can guess it; fall back to the
        # main stream for good the first time the sub-stream yields nothing.
        self._substream = (
            substream_url(camera_config.rtsp_url)
            if config.use_substream and camera_config.ingest_mode == "rtsp_pull"
            else None
        )
        self._frames_since_start = 0
        # Hardware decoder for this camera, None = software. Dropped for good
        # the first time it gives no frames.
        self._hw = hw_decode.choose()

    @property
    def decoder(self) -> str:
        return self._hw or "software"

    @property
    def using_substream(self) -> bool:
        return self._substream is not None

    def _get_source_url(self) -> str:
        if self.config.ingest_mode == "rtsp_pull":
            return self._substream or self.config.rtsp_url or ""
        else:
            return f"rtmp://localhost/live/{self.config.stream_key}"

    def _build_ffmpeg_cmd(self) -> list[str]:
        source = self._get_source_url()
        cmd = [
            config.ffmpeg_path,
            "-hide_banner",
            "-loglevel", "error",
        ]

        if self.config.ingest_mode == "rtsp_pull":
            cmd += ["-rtsp_transport", "tcp", "-timeout", "5000000"]

        cmd += hw_decode.input_args(self._hw)
        cmd += [
            "-i", source,
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{config.frame_width}x{config.frame_height}",
            "-r", str(config.max_decode_fps),
            "-an",
            "pipe:1",
        ]
        return cmd

    async def start(self):
        cmd = self._build_ffmpeg_cmd()
        logger.info(f"[{self.config.name}] Starting FFmpeg: {' '.join(cmd[:6])}...")

        self._stop_event.clear()
        self.process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=self.frame_size * 2,
        )
        self._running = True
        self.reconnect_attempts = 0
        self._frames_since_start = 0

    async def stop(self):
        self._running = False
        self._stop_event.set()
        proc = self.process
        self.process = None
        if proc:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait)

    def read_frame(self) -> np.ndarray | None:
        """Read one raw frame. Returns None on stream error."""
        if not self.process or not self.process.stdout:
            return None

        raw = self.process.stdout.read(self.frame_size)
        if len(raw) != self.frame_size:
            return None
        self._frames_since_start += 1

        return np.frombuffer(raw, dtype=np.uint8).reshape(
            (config.frame_height, config.frame_width, 3)
        )

    async def reconnect(self) -> bool:
        """Attempt to reconnect. Returns True if successful."""
        if not self._running:
            return False

        if self._hw and self._frames_since_start == 0:
            # The hardware decoder never produced a frame (unsupported codec
            # or profile, device busy): software from now on, same stream.
            logger.warning(f"[{self.config.name}] {self._hw} decoding gave no video; decoding in software")
            self._hw = None
            await self.stop()
            try:
                await self.start()
                return True
            except Exception as e:
                logger.error(f"[{self.config.name}] Software-decode start failed: {e}")
                return False

        if self._substream and self._frames_since_start == 0:
            # The guessed sub-stream never produced a frame: wrong URL or
            # disabled on this NVR. Switch to the main stream immediately.
            logger.warning(f"[{self.config.name}] Sub-stream gave no video; using main stream")
            self._substream = None
            await self.stop()
            try:
                await self.start()
                return True
            except Exception as e:
                logger.error(f"[{self.config.name}] Main-stream start failed: {e}")
                return False

        self.reconnect_attempts += 1
        if self.reconnect_attempts > self.max_reconnects:
            logger.error(f"[{self.config.name}] Max reconnects exceeded")
            return False

        wait = min(5 * self.reconnect_attempts, 30)
        logger.warning(f"[{self.config.name}] Reconnecting in {wait}s (attempt {self.reconnect_attempts})")
        try:
            await asyncio.wait_for(asyncio.shield(self._stop_event.wait()), timeout=wait)
            # stop_event fired before the wait elapsed — shutdown in progress
            return False
        except asyncio.TimeoutError:
            pass  # normal case: waited the full backoff interval

        if not self._running:
            return False

        await self.stop()
        try:
            await self.start()
            return True
        except Exception as e:
            logger.error(f"[{self.config.name}] Reconnect failed: {e}")
            return False

    @property
    def is_running(self) -> bool:
        return self._running and self.process is not None and self.process.poll() is None
