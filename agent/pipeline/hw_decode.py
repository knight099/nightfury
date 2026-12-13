"""Hardware video decoding for the camera FFmpeg processes.

Decoding the RTSP stream is now the largest CPU cost on the box (the Rust
frame loop and engine made everything after it cheap), and most boxes have a
video decoder sitting idle: Intel/AMD graphics (VAAPI, or Quick Sync),
NVIDIA (NVDEC), Raspberry Pi 4 (V4L2 mem2mem), Macs (VideoToolbox), Windows
PCs (D3D11VA).

``HW_DECODE`` = ``auto`` (default) | ``off`` | ``vaapi`` | ``qsv`` | ``cuda`` |
``v4l2m2m`` | ``videotoolbox`` | ``d3d11va``. ``auto`` picks the first one
that this FFmpeg build lists and this machine has the device for. A decoder
that gives no frames is dropped for that camera and FFmpeg restarts in
software (``stream_ingest.StreamIngest.reconnect``); the heartbeat reports
the decoder each camera ended up with.

Frames still come out of FFmpeg as BGR24 at the configured size, so nothing
after the decoder changes.
"""
from __future__ import annotations

import glob
import logging
import os
import platform
import subprocess
from functools import lru_cache

from config import config

logger = logging.getLogger(__name__)

DECODERS = ("vaapi", "qsv", "cuda", "v4l2m2m", "videotoolbox", "d3d11va")


@lru_cache(maxsize=4)
def ffmpeg_hwaccels(ffmpeg: str) -> frozenset[str]:
    """``ffmpeg -hwaccels`` plus ``v4l2m2m`` when the build has the
    ``h264_v4l2m2m`` decoder (it is a codec, not an hwaccel)."""
    names: set[str] = set()
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-hwaccels"], capture_output=True, text=True, timeout=10).stdout
        names |= {ln.strip() for ln in out.splitlines()[1:] if ln.strip()}
        dec = subprocess.run([ffmpeg, "-hide_banner", "-decoders"], capture_output=True, text=True, timeout=10).stdout
        if "h264_v4l2m2m" in dec:
            names.add("v4l2m2m")
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not list FFmpeg hardware decoders (%s); decoding in software", exc)
    return frozenset(names)


def _render_node() -> str | None:
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else None


def _gpu_vendor(node: str) -> str:
    """``0x8086`` Intel, ``0x1002`` AMD, ``0x10de`` NVIDIA, or ''."""
    try:
        card = os.path.basename(node)
        with open(f"/sys/class/drm/{card}/device/vendor") as fh:
            return fh.read().strip().lower()
    except OSError:
        return ""


def _has_device(name: str) -> bool:
    system = platform.system()
    if name in ("vaapi", "qsv"):
        node = _render_node()
        if node is None:
            return False
        return name == "vaapi" or _gpu_vendor(node) == "0x8086"
    if name == "cuda":
        return os.path.exists("/dev/nvidia0") or system == "Windows"
    if name == "v4l2m2m":
        # Pi 4's bcm2835-codec decoder; Pi 5 has no H.264 block.
        return any(os.path.exists(p) for p in ("/dev/video10", "/dev/video-dec0"))
    if name == "videotoolbox":
        return system == "Darwin"
    if name == "d3d11va":
        return system == "Windows"
    return False


def choose(mode: str | None = None, ffmpeg: str | None = None) -> str | None:
    """The decoder to try for a new FFmpeg process, or None for software."""
    mode = (mode or config.hw_decode or "off").lower()
    ffmpeg = ffmpeg or config.ffmpeg_path
    if mode in ("off", "", "none", "software"):
        return None
    have = ffmpeg_hwaccels(ffmpeg)
    if mode != "auto":
        if mode not in DECODERS:
            logger.warning("HW_DECODE=%s unknown (one of %s); decoding in software", mode, ", ".join(DECODERS))
            return None
        if mode not in have:
            logger.warning("HW_DECODE=%s: this FFmpeg build lacks it; decoding in software", mode)
            return None
        return mode
    # NVIDIA first (its own engine), then Intel/AMD, then the boards.
    for name in ("cuda", "qsv", "vaapi", "v4l2m2m", "videotoolbox", "d3d11va"):
        if name in have and _has_device(name):
            return name
    return None


def input_args(name: str | None) -> list[str]:
    """FFmpeg options that go before ``-i`` for decoder ``name``.

    Without ``-hwaccel_output_format`` FFmpeg copies each decoded frame back
    to system memory, where the existing ``-s``/``-pix_fmt bgr24`` scaling
    applies unchanged. When the device is missing or refuses the stream,
    FFmpeg (7.x) exits without a frame; ``StreamIngest.reconnect`` sees that
    and restarts the camera in software.
    """
    if name is None:
        return []
    if name == "vaapi":
        node = _render_node()
        return ["-hwaccel", "vaapi"] + (["-hwaccel_device", node] if node else [])
    if name == "v4l2m2m":
        return ["-c:v", "h264_v4l2m2m"]
    return ["-hwaccel", name]
