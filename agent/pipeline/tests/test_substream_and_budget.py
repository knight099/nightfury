"""Sub-stream URL derivation, shared detectors, and the Gemini cost guard."""
import pytest

from stream_ingest import substream_url


@pytest.mark.parametrize("main,sub", [
    ("rtsp://u:p@10.0.0.2:554/Streaming/Channels/101", "rtsp://u:p@10.0.0.2:554/Streaming/Channels/102"),
    ("rtsp://u:p@10.0.0.2/Streaming/channels/1601?transportmode=unicast",
     "rtsp://u:p@10.0.0.2/Streaming/channels/1602?transportmode=unicast"),
    ("rtsp://u:p@10.0.0.3:554/cam/realmonitor?channel=4&subtype=0",
     "rtsp://u:p@10.0.0.3:554/cam/realmonitor?channel=4&subtype=1"),
    ("rtsp://u:p@10.0.0.4/media/video1", "rtsp://u:p@10.0.0.4/media/video2"),
])
def test_substream_known_brands(main, sub):
    assert substream_url(main) == sub


@pytest.mark.parametrize("url", [
    None, "", "rtsp://10.0.0.5/live", "rtsp://10.0.0.2/Streaming/Channels/102",
    "rtsp://10.0.0.3/cam/realmonitor?channel=1&subtype=1",
])
def test_substream_unknown_or_already_sub(url):
    assert substream_url(url) is None


def test_shared_detectors_are_singletons():
    from pose_detector import shared_pose
    from yolo_detector import shared_yolo

    assert shared_yolo() is shared_yolo()
    assert shared_pose() is shared_pose()


def test_gemini_budget_interval_and_daily_cap(monkeypatch):
    from camera_worker import CameraWorker
    from config import config

    monkeypatch.setattr(config, "gemini_min_interval_seconds", 30.0)
    monkeypatch.setattr(config, "gemini_daily_cap_per_camera", 3)
    w = CameraWorker.__new__(CameraWorker)  # only the budget fields are needed
    w._gemini_last_call, w._gemini_day, w._gemini_today = 0.0, "", 0

    t = 1_800_000_000.0
    assert w._gemini_budget_ok(t) is True
    assert w._gemini_budget_ok(t + 10) is False  # inside interval
    assert w._gemini_budget_ok(t + 31) is True
    assert w._gemini_budget_ok(t + 62) is True
    assert w._gemini_budget_ok(t + 93) is False  # daily cap of 3 reached
    assert w._gemini_budget_ok(t + 86400) is True  # next day resets
