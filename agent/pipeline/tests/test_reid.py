"""Appearance vectors for cross-camera re-identification."""
import cv2
import numpy as np

from models import BoundingBox, CameraConfig
from reid import AppearanceDescriber, stripes_vector

RNG = np.random.default_rng(0)
RED, NAVY, BLUE, GREEN, BLACK, GREY = (40, 40, 200), (90, 40, 20), (200, 80, 30), (40, 160, 40), (25, 25, 25), (120, 120, 120)


def person(top, bottom, bg, gain=1.0, shift=0, w=60, h=150):
    img = np.full((h + 40, w + 30, 3), bg, np.uint8)
    x0, y0 = 15 + shift, 20
    cv2.ellipse(img, (x0 + w // 2, y0 + 12), (10, 12), 0, 0, 360, (80, 110, 150), -1)
    cv2.rectangle(img, (x0 + 5, y0 + 25), (x0 + w - 5, y0 + 80), top, -1)
    cv2.rectangle(img, (x0 + 10, y0 + 80), (x0 + w // 2 - 2, y0 + h), bottom, -1)
    cv2.rectangle(img, (x0 + w // 2 + 2, y0 + 80), (x0 + w - 10, y0 + h), bottom, -1)
    img = np.clip(img.astype(np.float32) * gain + RNG.normal(0, 8, img.shape), 0, 255).astype(np.uint8)
    return img[y0 - 5:y0 + h + 5, 5:w + 25]


def test_same_clothes_score_above_threshold_different_below():
    a = stripes_vector(person(RED, NAVY, (60, 70, 60)))
    same = [person(RED, NAVY, (150, 150, 140), gain=g, shift=s) for g, s in ((0.8, 3), (1.2, -3), (0.7, 5))]
    diff = [person(BLUE, NAVY, (60, 70, 60)), person(GREEN, BLACK, (60, 70, 60)), person(RED, GREY, (60, 70, 60))]
    same_s = [float(a @ stripes_vector(c)) for c in same]
    diff_s = [float(a @ stripes_vector(c)) for c in diff]
    assert min(same_s) >= 0.86            # backend reid_strong_score (stripes-v2)
    assert max(diff_s[:2]) < 0.825        # other colours: below reid_min_score
    assert diff_s[2] < min(same_s)        # same shirt, other trousers: ranks below


def test_vector_is_unit_length_and_fixed_size():
    v1 = stripes_vector(person(RED, NAVY, (60, 70, 60)))
    v2 = stripes_vector(cv2.resize(person(RED, NAVY, (60, 70, 60)), (30, 200)))
    assert v1.shape == v2.shape and abs(float(np.linalg.norm(v1)) - 1) < 1e-5


def test_describe_only_people_big_enough():
    frame = np.zeros((720, 1280, 3), np.uint8)
    frame[100:260, 200:270] = person(RED, NAVY, (60, 70, 60))[:160, :70]
    boxes = [BoundingBox(200, 100, 270, 260, "person"), BoundingBox(400, 100, 480, 260, "vehicle"),
             BoundingBox(10, 10, 15, 20, "person"), BoundingBox(-20, 600, 40, 900, "person")]
    out = AppearanceDescriber().describe(frame, boxes)
    assert [o["bbox"] for o in out] == [[200, 100, 270, 260], [0, 600, 40, 720]]
    assert all(o["model"] == "stripes-v2" and len(o["vector"]) == len(out[0]["vector"]) for o in out)


def test_bad_model_path_falls_back(tmp_path):
    bad = tmp_path / "nope.onnx"
    bad.write_bytes(b"not a model")
    assert AppearanceDescriber(str(bad)).model == "stripes-v2"


def test_assignment_carries_the_org_switch():
    base = {"camera_id": "c", "org_id": "o", "ingest_mode": "rtsp_pull"}
    assert CameraConfig.from_assignment(base).reid is False
    assert CameraConfig.from_assignment({**base, "reid": True}).reid is True


def test_packager_attaches_appearance_only_when_on(tmp_path):
    import asyncio

    asyncio.run(_packager_case(tmp_path))


async def _packager_case(tmp_path):
    from event_outbox import EventOutbox
    from event_packager import EventPackager
    from models import DetectedEvent
    from ring_buffer import RingBuffer

    class Sender:
        async def deliver(self, event_id):
            return "retry"

    frame = np.zeros((720, 1280, 3), np.uint8)
    frame[100:260, 200:270] = person(RED, NAVY, (60, 70, 60))[:160, :70]
    ev = DetectedEvent("person", 0.9, "low", "p", [BoundingBox(200, 100, 270, 260, "person")])
    payloads = {}
    for on in (False, True):
        outbox = EventOutbox(str(tmp_path / str(on)))
        pk = EventPackager(gcs=None, api=None, outbox=outbox)
        pk.sender = Sender()
        cfg = CameraConfig("c", "o", "cam", "rtsp_pull", reid=on)
        eid = await pk.package_and_send(ev, frame, RingBuffer(), cfg)
        payloads[on] = (await outbox.get(eid)).payload
        outbox.close()
    assert payloads[True]["appearance"][0]["bbox"] == [200, 100, 270, 260]
    assert "appearance" not in payloads[False]
