"""nwframe's Rust stages give what the Python ones give.

Each test runs the Python implementation (RUST_STAGES=off) and the Rust one
on the same input. Skipped when the extension is not built.
"""
import math
import os
import threading

import cv2
import numpy as np
import pytest

import nwaccel
from config import config

pytestmark = pytest.mark.skipif(nwaccel.nwframe is None, reason="nwframe not built")


@pytest.fixture
def python_only(monkeypatch):
    def off():
        monkeypatch.setattr(config, "rust_stages", "off")

    def on():
        monkeypatch.setattr(config, "rust_stages", "auto")

    return off, on


def _scene(seed: int, frames: int = 120, people: int = 6):
    """Boxes of people walking about, with jitter, misses, low-confidence
    detections and people entering and leaving."""
    rng = np.random.default_rng(seed)
    pos = rng.uniform([50, 50], [1100, 500], (people, 2))
    vel = rng.normal(0, 6, (people, 2))
    size = rng.uniform([40, 90], [90, 200], (people, 2))
    alive = rng.random(people) < 0.7
    out = []
    for _ in range(frames):
        pos += vel + rng.normal(0, 1.5, pos.shape)
        flip = rng.random(people) < 0.02
        alive = np.where(flip, ~alive, alive)
        boxes, conf = [], []
        for i in range(people):
            if not alive[i] or rng.random() < 0.08:
                continue
            x, y = pos[i]
            w, h = size[i] * rng.uniform(0.95, 1.05, 2)
            boxes.append([x, y, x + w, y + h])
            conf.append(float(rng.choice([rng.uniform(0.3, 1.0), rng.uniform(0.11, 0.25)], p=[0.85, 0.15])))
        out.append((np.array(boxes, dtype=np.float64).reshape(-1, 4), np.array(conf, dtype=np.float64)))
    return out


@pytest.mark.parametrize("seed", range(6))
def test_bytetrack_and_smoother_match(seed):
    from sv_vendor import ByteTrack, Detections
    from sv_vendor.smoother import DetectionsSmoother

    py_bt, py_sm = ByteTrack(), DetectionsSmoother(length=3)
    rs = nwaccel.nwframe.Tracker(smooth_length=3)
    for boxes, conf in _scene(seed):
        if len(boxes):
            det = Detections(xyxy=boxes.astype(np.float32), confidence=conf.astype(np.float32),
                             class_id=np.zeros(len(boxes), dtype=int))
        else:
            det = Detections.empty()
        tracked = py_sm.update_with_detections(py_bt.update_with_detections(det))
        rb, rc, rid = rs.update(boxes, conf)
        assert list(map(int, tracked.tracker_id)) == list(map(int, rid))
        np.testing.assert_allclose(tracked.xyxy.reshape(-1, 4), rb, atol=1e-3)


@pytest.mark.parametrize("seed", range(4))
def test_line_counts_match(seed):
    from sv_vendor import Detections, LineZone, Point, Position

    lines = [(0, 360, 1280, 360), (640, 0, 640, 720), (100, 100, 900, 600)]
    py = [LineZone(Point(*l[:2]), Point(*l[2:]), triggering_anchors=(Position.BOTTOM_CENTER,)) for l in lines]
    rs = [nwaccel.nwframe.LineCounter(*map(float, l), ["BOTTOM_CENTER"], 1) for l in lines]
    tracker = nwaccel.nwframe.Tracker(smooth_length=0)
    for boxes, conf in _scene(seed, frames=200):
        b, _, ids = tracker.update(boxes, conf)
        if not len(ids):
            continue
        det = Detections(xyxy=b.astype(np.float32), confidence=np.ones(len(b), np.float32),
                         class_id=np.zeros(len(b), dtype=int), tracker_id=ids.astype(int))
        for p, r in zip(py, rs):
            assert tuple(map(list, p.trigger(det))) == r.trigger(b, ids)
    for p, r in zip(py, rs):
        assert (p.in_count, p.out_count) == (r.in_count, r.out_count)
    assert sum(r.in_count + r.out_count for r in rs) > 0


def test_polygon_zone_matches():
    from sv_vendor import Detections, PolygonZone, Position

    rng = np.random.default_rng(3)
    agree = total = 0
    for _ in range(40):
        c = rng.uniform(200, 900, 2)
        n = int(rng.integers(3, 8))
        ang = np.sort(rng.uniform(0, 2 * math.pi, n))
        rad = rng.uniform(80, 300, n)
        pts = np.stack([c[0] + rad * np.cos(ang), c[1] + rad * np.sin(ang)], 1).astype(int)
        py = PolygonZone(polygon=pts, triggering_anchors=(Position.CENTER,))
        rs = nwaccel.nwframe.PolygonZone([tuple(map(float, p)) for p in pts], ["CENTER"])
        xy = rng.uniform(0, 1200, (200, 2))
        wh = rng.uniform(10, 150, (200, 2))
        boxes = np.hstack([xy, xy + wh])
        det = Detections(xyxy=boxes.astype(np.float32), confidence=np.ones(200, np.float32), class_id=np.zeros(200, int))
        a = list(py.trigger(det))
        b = rs.trigger(boxes)
        agree += sum(x == y for x, y in zip(a, b))
        total += len(a)
    # cv2.fillPoly's outline pixels are matched to half a pixel, not bit for bit.
    assert agree / total > 0.995


def test_point_in_polygon_matches(python_only):
    import yolo_detector

    off, on = python_only
    rng = np.random.default_rng(5)
    pts = [[100, 100], [500, 120], [450, 400], [250, 300], [120, 380]]
    xs = rng.uniform(0, 600, (500, 2))
    on()
    rust = [yolo_detector.point_in_polygon(x, y, pts) for x, y in xs]
    off()
    py = [yolo_detector.point_in_polygon(x, y, pts) for x, y in xs]
    assert rust == py


def test_pose_rules_match(python_only):
    import person_down
    import pose_detector
    from models import BoundingBox

    off, on = python_only
    rng = np.random.default_rng(11)
    for _ in range(500):
        kps = [(float(rng.uniform(0, 600)), float(rng.uniform(0, 600)), float(rng.uniform(0, 1))) for _ in range(17)]
        on()
        r = pose_detector.classify_pose(kps, 0.3)
        off()
        p = pose_detector.classify_pose(kps, 0.3)
        assert r == p
        x1, y1 = rng.integers(0, 400, 2)
        b = BoundingBox(int(x1), int(y1), int(x1 + rng.integers(5, 300)), int(y1 + rng.integers(5, 300)), "person")
        pose = pose_detector.PersonPose(bbox=b, keypoints=kps)
        assert nwaccel.nwframe.is_lying(b.x1, b.y1, b.x2, b.y2, kps, 0.3) == person_down.is_lying(pose, 0.3)


def _crops():
    rng = np.random.default_rng(2)
    for h, w in [(200, 80), (128, 64), (60, 30), (31, 13), (400, 150), (97, 41)]:
        img = np.zeros((h, w, 3), np.uint8)
        img[: h // 2] = rng.integers(0, 255, 3)
        img[h // 2:] = rng.integers(0, 255, 3)
        img = cv2.add(img, rng.integers(0, 40, (h, w, 3), dtype=np.uint8))
        cv2.circle(img, (w // 2, h // 5), max(3, w // 6), tuple(int(v) for v in rng.integers(0, 255, 3)), -1)
        yield img
        yield np.ascontiguousarray(img[:, ::-1])  # non-contiguous source copied


def test_reid_vector_matches():
    import reid

    for crop in _crops():
        a = reid.stripes_vector(crop)
        b = reid.stripes_vector_py(crop)
        assert a.shape == b.shape == (480,)
        assert float(np.dot(a, b)) > 0.995


def test_snapshot_encoders():
    nw = nwaccel.nwframe
    frame = np.zeros((720, 1280, 3), np.uint8)
    frame[:, :640] = (20, 120, 200)
    webp = nw.encode_webp(frame, 70.0)
    back = cv2.imdecode(np.frombuffer(webp, np.uint8), cv2.IMREAD_COLOR)
    assert back.shape == frame.shape and abs(int(back[100, 100, 2]) - 200) < 8
    jpg = cv2.imdecode(np.frombuffer(nw.encode_jpeg(frame, 80), np.uint8), cv2.IMREAD_COLOR)
    assert jpg.shape == frame.shape
    snap = nw.annotate_webp(frame, [(100, 200, 300, 500, "person 91%")], 95.0)
    drawn = cv2.imdecode(np.frombuffer(snap, np.uint8), cv2.IMREAD_COLOR)
    # The box edge is #1E90FF (BGR 30, 144, 255); the source frame is untouched.
    assert np.abs(drawn[350, 100].astype(int) - (30, 144, 255)).max() < 25
    assert frame[350, 100].tolist() == [20, 120, 200]


def _frames():
    cap_frames = []
    rng = np.random.default_rng(0)
    for i in range(4):
        f = np.full((720, 1280, 3), 90, np.uint8)
        cv2.rectangle(f, (200 + 40 * i, 150), (330 + 40 * i, 600), (40, 60, 160), -1)
        cv2.circle(f, (265 + 40 * i, 110), 50, (150, 170, 200), -1)
        cap_frames.append(cv2.add(f, rng.integers(0, 20, f.shape, dtype=np.uint8)))
    return cap_frames


@pytest.mark.parametrize("module,cls", [("yolo_detector", "YoloDetector"), ("pose_detector", "PoseDetector")])
def test_detectors_match_and_batch(python_only, module, cls):
    import importlib

    mod = importlib.import_module(module)
    off, on = python_only
    on()
    rust = getattr(mod, cls)()
    off()
    py = getattr(mod, cls)()
    on()
    if not (rust.available and py.available):
        pytest.skip("model files missing")
    assert rust.backend == "rust" and py.backend == "python"

    def boxes(out):
        return sorted((d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2) for d in out)

    frames = _frames()
    for f in frames:
        a, b = rust.detect(f), py.detect(f)
        assert len(a) == len(b)
        for x, y in zip(boxes(a), boxes(b)):
            assert max(abs(p - q) for p, q in zip(x, y)) <= 2
    # Several cameras at once: the engine batches, each gets its own answer.
    want = [boxes(rust.detect(f)) for f in frames]
    got = [None] * len(frames)

    def call(i):
        got[i] = boxes(rust.detect(frames[i]))

    threads = [threading.Thread(target=call, args=(i,)) for i in range(len(frames)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == want


TINY_REID = os.path.join(os.path.dirname(__file__), "fixtures", "tiny_reid.onnx")


def test_onnx_reid_embedder_matches_opencv(python_only):
    """REID_MODEL_PATH on the Rust engine (one batched run per event) gives
    the vectors OpenCV's dnn path gives. The fixture is a tiny random conv
    net with the re-ID input/output layout (N,3,256,128 -> N,D,1,1)."""
    import reid

    off, on = python_only
    on()
    rust = reid.AppearanceDescriber(TINY_REID)
    off()
    py = reid.AppearanceDescriber(TINY_REID)
    on()
    if rust.backend != "rust":
        pytest.skip("Rust inference unavailable (no onnxruntime library)")
    assert py._net is not None and rust.model == py.model == "onnx:tiny_reid.onnx"

    class Box:
        def __init__(self, x1, y1, x2, y2):
            self.x1, self.y1, self.x2, self.y2, self.label = x1, y1, x2, y2, "person"

    rng = np.random.default_rng(3)
    for frame in _frames():
        boxes = []
        for _ in range(7):
            w, h = int(rng.integers(13, 300)), int(rng.integers(29, 500))
            x, y = int(rng.integers(0, 1280 - w)), int(rng.integers(0, 720 - h))
            boxes.append(Box(x, y, x + w, y + h))
        a, b = rust.describe(frame, boxes), py.describe(frame, boxes)
        assert [e["bbox"] for e in a] == [e["bbox"] for e in b] and len(a) == 7
        for x, y in zip(a, b):
            assert float(np.dot(x["vector"], y["vector"])) > 0.999
    crop = np.ascontiguousarray(_frames()[0][100:400, 200:330])
    assert float(np.dot(rust.vector(crop), py.vector(crop))) > 0.999


def test_provider_falls_back_to_cpu(monkeypatch):
    """INFERENCE_PROVIDER names a provider this onnxruntime build lacks: the
    model still loads, on CPU, and says why."""
    import yolo_detector

    if nwaccel.inference() is None:
        pytest.skip("Rust inference unavailable")
    if not os.path.exists(config.yolo_model_path):
        pytest.skip("model files missing")
    with pytest.raises(ValueError):
        nwaccel.nwframe.Detector(config.yolo_model_path, "detect", provider="tpu")
    monkeypatch.setattr(config, "inference_provider", "cuda")
    d = yolo_detector.YoloDetector()
    assert d.backend == "rust"
    import onnxruntime
    if "CUDAExecutionProvider" not in onnxruntime.get_available_providers():
        assert d.engine.provider.startswith("cpu (cuda:")
    assert nwaccel.ort_providers()[-1] == "CPUExecutionProvider"


def test_int8_model_file(monkeypatch, tmp_path):
    base = tmp_path / "m.onnx"
    base.write_bytes(b"x")
    monkeypatch.setattr(config, "yolo_precision", "int8")
    assert nwaccel.model_file(str(base)) == str(base)  # no int8 file: float
    (tmp_path / "m.int8.onnx").write_bytes(b"x")
    assert nwaccel.model_file(str(base)) == str(tmp_path / "m.int8.onnx")
    monkeypatch.setattr(config, "yolo_precision", "fp32")
    assert nwaccel.model_file(str(base)) == str(base)
