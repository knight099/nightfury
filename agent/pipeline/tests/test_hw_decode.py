import asyncio

import hw_decode
from config import config


def _probe(monkeypatch, accels, devices):
    monkeypatch.setattr(hw_decode, "ffmpeg_hwaccels", lambda ffmpeg: frozenset(accels))
    monkeypatch.setattr(hw_decode, "_has_device", lambda name: name in devices)


def test_off_and_unknown(monkeypatch):
    _probe(monkeypatch, {"vaapi"}, {"vaapi"})
    assert hw_decode.choose("off") is None
    assert hw_decode.choose("bogus") is None
    assert hw_decode.input_args(None) == []


def test_explicit_needs_ffmpeg_support(monkeypatch):
    _probe(monkeypatch, {"vaapi"}, set())
    assert hw_decode.choose("vaapi") == "vaapi"  # asked for: tried, fallback catches it
    assert hw_decode.choose("cuda") is None  # this FFmpeg cannot


def test_auto_picks_by_device(monkeypatch):
    _probe(monkeypatch, {"vaapi", "qsv", "cuda", "v4l2m2m"}, set())
    assert hw_decode.choose("auto") is None  # no device: software
    _probe(monkeypatch, {"vaapi", "qsv", "cuda", "v4l2m2m"}, {"vaapi"})
    assert hw_decode.choose("auto") == "vaapi"
    _probe(monkeypatch, {"vaapi", "qsv", "cuda"}, {"vaapi", "qsv", "cuda"})
    assert hw_decode.choose("auto") == "cuda"
    _probe(monkeypatch, {"v4l2m2m"}, {"v4l2m2m"})
    assert hw_decode.choose("auto") == "v4l2m2m"


def test_input_args(monkeypatch):
    monkeypatch.setattr(hw_decode, "_render_node", lambda: "/dev/dri/renderD128")
    assert hw_decode.input_args("vaapi") == ["-hwaccel", "vaapi", "-hwaccel_device", "/dev/dri/renderD128"]
    assert hw_decode.input_args("v4l2m2m") == ["-c:v", "h264_v4l2m2m"]
    assert hw_decode.input_args("cuda") == ["-hwaccel", "cuda"]


def test_ingest_drops_decoder_that_gives_no_frames(monkeypatch):
    import stream_ingest
    from models import CameraConfig

    monkeypatch.setattr(config, "use_substream", True)
    monkeypatch.setattr(hw_decode, "choose", lambda *a, **k: "vaapi")
    cam = CameraConfig(camera_id="c", name="c", org_id="o", ingest_mode="rtsp_pull",
                       rtsp_url="rtsp://nvr/Streaming/Channels/101")
    s = stream_ingest.StreamIngest(cam)
    assert s.decoder == "vaapi" and s.using_substream
    assert "-hwaccel" in s._build_ffmpeg_cmd()
    starts = []

    async def start():
        starts.append(s._build_ffmpeg_cmd())

    async def stop():
        pass

    s._running = True
    monkeypatch.setattr(s, "start", start)
    monkeypatch.setattr(s, "stop", stop)
    assert asyncio.run(s.reconnect())
    # Hardware dropped first; the sub-stream is kept until it too fails.
    assert s.decoder == "software" and s.using_substream
    assert "-hwaccel" not in starts[-1]
    assert asyncio.run(s.reconnect())
    assert not s.using_substream
