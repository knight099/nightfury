"""Both frame loops on a real FFmpeg feed, plus the FRAME_LOOP fallback."""
import asyncio
import shutil
import subprocess

import pytest

import frame_source
from config import config
from event_packager import EventPackager

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
needs_rust = pytest.mark.skipif(not frame_source.rust_available(), reason="nwframe not built")


class FeedStream:
    """A StreamIngest stand-in: FFmpeg's moving test pattern as raw BGR24, in real time
    (the sampler rate-limits on the wall clock)."""

    def __init__(self, seconds: float):
        w, h, fps = config.frame_width, config.frame_height, config.max_decode_fps
        self.frame_size = w * h * 3
        self.process = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-re", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={fps}",
             "-t", str(seconds), "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
            stdout=subprocess.PIPE,
        )

    def read_frame(self):
        import numpy as np

        raw = self.process.stdout.read(self.frame_size)
        if len(raw) < self.frame_size:
            return None
        return np.frombuffer(raw, dtype=np.uint8).reshape(config.frame_height, config.frame_width, 3)

    def close(self):
        self.process.kill()
        self.process.wait()


async def drain(source) -> int:
    samples = 0
    while (frame := await source.next_sample()) is not None:
        assert frame.shape == (config.frame_height, config.frame_width, 3)
        samples += 1
    return samples


def test_choose_falls_back_without_extension(monkeypatch):
    monkeypatch.setattr(frame_source, "nwframe", None)
    assert frame_source.choose("rust") == "python"
    assert frame_source.choose("auto") == "python"
    assert frame_source.choose("python") == "python"


@needs_rust
def test_choose_prefers_rust_when_built():
    assert frame_source.choose("auto") == "rust"
    assert frame_source.choose("python") == "python"


@needs_ffmpeg
@pytest.mark.parametrize("mode", ["python", pytest.param("rust", marks=needs_rust)])
def test_source_samples_whole_feed(mode):
    stream = FeedStream(seconds=4)
    source = frame_source.make_source(stream, idle_fps=1.0, active_fps=5.0, mode=mode)
    try:
        samples = asyncio.run(drain(source))
        assert source.kind == mode
        assert source.frames_processed == 40
        # The pattern moves every frame: motion keeps the sampler at ~5 fps.
        assert 10 <= samples <= 25
        assert source.last_frame is not None
    finally:
        source.close()
        stream.close()


@needs_ffmpeg
@needs_rust
@pytest.mark.parametrize("clip_format", ["yuv420p", "jpeg"])
def test_rust_clip_encodes_to_mp4(monkeypatch, clip_format):
    monkeypatch.setattr(config, "clip_format", clip_format)
    stream = FeedStream(seconds=4)
    source = frame_source.make_source(stream, idle_fps=1.0, active_fps=5.0, mode="rust")
    try:
        asyncio.run(drain(source))
        assert len(source.ring_buffer) == 40
        args, data, count = source.ring_buffer.get_clip_input(5)
        assert count == 40 and data
        packager = EventPackager.__new__(EventPackager)
        clip = asyncio.run(packager._cut_clip(source.ring_buffer))
        assert clip is not None and clip[4:8] == b"ftyp"
    finally:
        source.close()
        stream.close()
