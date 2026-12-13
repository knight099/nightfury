import logging
import threading
from dataclasses import dataclass, field

import cv2
import numpy as np

from config import config
from models import EDGE_ONLY_EVENT_TYPES, BoundingBox, CameraConfig, DetectedEvent
from nwaccel import inference, model_file, ort_providers, rust
from sv_vendor import Detections, PolygonZone, Position

logger = logging.getLogger(__name__)

COCO_TO_EVENT_TYPE = {
    "person": "person",
    "car": "vehicle",
    "truck": "vehicle",
    "bus": "vehicle",
    "motorcycle": "vehicle",
    "dog": "animal",
    "cat": "animal",
    "bird": "animal",
    "horse": "animal",
}

FASTPATH_EVENT_TYPES = {"person", "vehicle", "animal", "intrusion"}


@dataclass
class YoloDetection:
    coco_class: str
    confidence: float
    bbox: BoundingBox


def point_in_polygon(x: float, y: float, points: list) -> bool:
    """Ray-casting point-in-polygon test. points is a list of [x, y] pairs.

    Kept — still used by camera_worker.py::_zone_for_bbox for the
    pose/step-sequence zone lookup, which is out of scope for this
    refactor (see Task 5 of the supervision-tracking-refactor plan)."""
    nw = rust()
    if nw is not None:
        return len(points) >= 3 and nw.point_in_polygon(float(x), float(y), [(float(p[0]), float(p[1])) for p in points])
    if len(points) < 3:
        return False
    inside = False
    n = len(points)
    j = n - 1
    for i in range(n):
        xi, yi = points[i][0], points[i][1]
        xj, yj = points[j][0], points[j][1]
        if ((yi > y) != (yj > y)) and (
            x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi
        ):
            inside = not inside
        j = i
    return inside


# _zone_containing is called once per detection per frame, and camera
# zones don't change frame-to-frame, so cache one PolygonZone per
# distinct zone-points shape rather than reconstructing it on every call.
_polygon_zone_cache: dict[tuple, "PolygonZone"] = {}


def _get_polygon_zone(zone: dict) -> "PolygonZone | None":
    points = zone.get("points", [])
    if len(points) < 3:
        return None
    key = tuple(tuple(p) for p in points)
    nw = rust()
    if nw is not None:
        rkey = ("rust",) + key
        if rkey not in _polygon_zone_cache:
            _polygon_zone_cache[rkey] = nw.PolygonZone([(float(p[0]), float(p[1])) for p in points], ["CENTER"])
        return _polygon_zone_cache[rkey]
    if key not in _polygon_zone_cache:
        polygon = np.array(points, dtype=np.float32)
        # Position.CENTER, not PolygonZone's default BOTTOM_CENTER: the
        # old ray-casting _zone_containing tested the bbox's own center
        # ((y1+y2)/2), not its bottom edge. Overriding to preserve that
        # exact membership test — this feeds real intrusion alerts, so a
        # library swap must not silently change which detections trigger
        # one. Switching to feet-based zone membership may be a real
        # future improvement, but it's a product decision, not a side
        # effect of this refactor.
        _polygon_zone_cache[key] = PolygonZone(polygon=polygon, triggering_anchors=(Position.CENTER,))
    return _polygon_zone_cache[key]


def _zone_containing(bbox: BoundingBox, zones: list) -> str | None:
    if rust() is not None:
        xyxy = np.array([[bbox.x1, bbox.y1, bbox.x2, bbox.y2]], dtype=np.float64)
        for zone in zones:
            pz = _get_polygon_zone(zone)
            if pz is not None and pz.trigger(xyxy)[0]:
                return zone.get("name", "unnamed")
        return None
    single = Detections(
        xyxy=np.array([[bbox.x1, bbox.y1, bbox.x2, bbox.y2]], dtype=np.float32),
        confidence=np.array([1.0], dtype=np.float32),
        class_id=np.zeros(1, dtype=int),
    )
    for zone in zones:
        pz = _get_polygon_zone(zone)
        if pz is None:
            continue
        if pz.trigger(single)[0]:
            return zone.get("name", "unnamed")
    return None


def map_detections(detections: list, camera_config: CameraConfig) -> list:
    """Maps raw YOLO detections to (event_type, detection, zone_name) candidates.

    A person inside a configured zone qualifies as an intrusion candidate. If
    "intrusion" is one of the camera's enabled events, only the intrusion
    candidate is emitted for that detection (not a redundant plain "person"
    candidate too) to avoid double-alerting on the same physical person. A
    person outside any zone, or on a camera where "intrusion" isn't enabled,
    still emits as a normal "person" candidate.
    """
    results = []
    enabled = set(camera_config.enabled_events)
    for d in detections:
        event_type = COCO_TO_EVENT_TYPE.get(d.coco_class)
        if event_type is None:
            continue
        if event_type == "person":
            zone = _zone_containing(d.bbox, camera_config.detection_zones)
            if zone is not None and "intrusion" in enabled:
                results.append(("intrusion", d, zone))
                continue
        results.append((event_type, d, None))
    return results


@dataclass
class Decision:
    action: str  # "drop", "escalate", or "emit"
    events: list = field(default_factory=list)


def decide(
    detections: list,
    camera_config: CameraConfig,
    fastpath_confidence: float,
    escalate_floor: float,
) -> Decision:
    """Three-way decision: drop (no relevant detection), escalate to Gemini,
    or emit events directly from YOLO output.

    `detections` must be a real list (possibly empty) of YoloDetection — never
    None. A None result from YoloDetector.detect() means inference errored and
    must be handled by the caller (escalate to Gemini) before decide() is
    ever invoked."""
    enabled = set(camera_config.enabled_events) - EDGE_ONLY_EVENT_TYPES
    if not enabled.issubset(FASTPATH_EVENT_TYPES):
        return Decision(action="escalate")

    candidates = [c for c in map_detections(detections, camera_config) if c[0] in enabled]
    if not candidates:
        return Decision(action="drop")

    best_confidence = max(c[1].confidence for c in candidates)
    if best_confidence < escalate_floor:
        return Decision(action="drop")
    if best_confidence < fastpath_confidence:
        return Decision(action="escalate")

    qualifying = [c for c in candidates if c[1].confidence >= fastpath_confidence]
    return Decision(action="emit", events=_build_events(qualifying))


def _build_events(qualifying: list) -> list:
    events = []

    for event_type in ("person", "vehicle", "animal"):
        group = [c for c in qualifying if c[0] == event_type]
        if not group:
            continue
        count = len(group)
        confidence = max(c[1].confidence for c in group)
        bboxes = [
            BoundingBox(x1=c[1].bbox.x1, y1=c[1].bbox.y1, x2=c[1].bbox.x2, y2=c[1].bbox.y2, label=c[1].coco_class)
            for c in group
        ]
        events.append(DetectedEvent(
            ai_model="yolo26n",
            event_type=event_type,
            confidence=confidence,
            severity="low",
            description=f"{count} {event_type} detected",
            bounding_boxes=bboxes,
        ))

    intrusions = [c for c in qualifying if c[0] == "intrusion"]
    zones = {}
    for c in intrusions:
        zones.setdefault(c[2], []).append(c)
    for zone_name, group in zones.items():
        count = len(group)
        confidence = max(c[1].confidence for c in group)
        bboxes = [
            BoundingBox(x1=c[1].bbox.x1, y1=c[1].bbox.y1, x2=c[1].bbox.x2, y2=c[1].bbox.y2, label=c[1].coco_class)
            for c in group
        ]
        description = (
            f"Person detected in {zone_name} zone" if count == 1
            else f"{count} people detected in {zone_name} zone"
        )
        events.append(DetectedEvent(
            ai_model="yolo26n",
            event_type="intrusion",
            confidence=confidence,
            severity="medium",
            description=description,
            bounding_boxes=bboxes,
            zone=zone_name,
        ))

    return events


COCO_CLASSES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
    "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
    "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
    "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator",
    "book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
]

YOLO_SCORE_THRESHOLD = 0.25


class YoloDetector:
    """ONNX-based YOLO26n inference (end-to-end/NMS-free export), CPU-only, fail-soft if the model is unavailable."""

    def __init__(self):
        self.available = False
        self.session = None
        self.input_name = None
        self.engine = None
        self.backend = "python"
        nw = inference()
        if nw is not None:
            try:
                self.engine = nw.Detector(
                    model_file(config.yolo_model_path), "detect", input_size=config.yolo_input_size,
                    max_batch=config.yolo_max_batch, provider=config.inference_provider,
                    score_threshold=YOLO_SCORE_THRESHOLD,
                )
                self.available = True
                self.backend = "rust"
                logger.info(f"YOLO model loaded from {config.yolo_model_path} (Rust engine, {self.engine.provider}, batch {self.engine.max_batch})")
                return
            except Exception as e:
                logger.warning(f"Rust YOLO engine failed ({e}); using onnxruntime from Python")
        try:
            import onnxruntime as ort
            self.session = ort.InferenceSession(
                model_file(config.yolo_model_path), providers=ort_providers()
            )
            self.input_name = self.session.get_inputs()[0].name
            self.available = True
            logger.info(f"YOLO model loaded from {config.yolo_model_path}")
        except Exception as e:
            logger.error(
                f"YOLO model failed to load ({e}); YOLO gating disabled, "
                "all frames will escalate to Gemini as before"
            )

    def detect(self, frame) -> list | None:
        """Returns a list of YoloDetection on a clean run (possibly empty if
        nothing was found), or None if inference threw mid-run. Callers must
        NOT treat None the same as an empty list — None means the frame could
        not be evaluated and should escalate to Gemini instead of being
        silently dropped."""
        if not self.available:
            return []
        if self.engine is not None:
            try:
                return [
                    YoloDetection(
                        coco_class=(name := COCO_CLASSES[int(r[5])] if 0 <= int(r[5]) < len(COCO_CLASSES) else "unknown"),
                        confidence=float(r[4]),
                        bbox=BoundingBox(x1=int(r[0]), y1=int(r[1]), x2=int(r[2]), y2=int(r[3]), label=name),
                    )
                    for r in self.engine.detect(frame)
                ]
            except Exception as e:
                logger.warning(f"YOLO inference failed: {e}")
                return None
        try:
            size = config.yolo_input_size
            letterboxed, scale, pad_x, pad_y = self._letterbox(frame, size)
            blob = self._preprocess(letterboxed)
            outputs = self.session.run(None, {self.input_name: blob})
            return self._postprocess(outputs[0], frame.shape, scale, pad_x, pad_y)
        except Exception as e:
            logger.warning(f"YOLO inference failed: {e}")
            return None

    def _letterbox(self, frame, size: int):
        h, w = frame.shape[:2]
        scale = min(size / h, size / w)
        nh, nw = int(round(h * scale)), int(round(w * scale))
        resized = cv2.resize(frame, (nw, nh))
        pad_x = (size - nw) // 2
        pad_y = (size - nh) // 2
        canvas = np.full((size, size, 3), 114, dtype=np.uint8)
        canvas[pad_y:pad_y + nh, pad_x:pad_x + nw] = resized
        return canvas, scale, pad_x, pad_y

    def _preprocess(self, letterboxed):
        rgb = cv2.cvtColor(letterboxed, cv2.COLOR_BGR2RGB)
        normalized = rgb.astype(np.float32) / 255.0
        chw = normalized.transpose(2, 0, 1)
        return np.expand_dims(chw, axis=0)

    def _postprocess(self, output, frame_shape, scale, pad_x, pad_y) -> list:
        # output shape: (1, 300, 6) end-to-end export -> [x1, y1, x2, y2, confidence, class_id]
        # in pixel coords relative to the letterboxed input. NMS already ran inside the
        # exported graph (end2end=True), so no cv2.dnn.NMSBoxes pass is needed here.
        preds = output[0]
        confidences = preds[:, 4]
        keep = confidences >= YOLO_SCORE_THRESHOLD
        preds = preds[keep]
        if len(preds) == 0:
            return []

        frame_h, frame_w = frame_shape[0], frame_shape[1]
        detections = []
        for bx1, by1, bx2, by2, confidence, raw_class_id in preds:
            fx1 = max(0, min(frame_w, (bx1 - pad_x) / scale))
            fy1 = max(0, min(frame_h, (by1 - pad_y) / scale))
            fx2 = max(0, min(frame_w, (bx2 - pad_x) / scale))
            fy2 = max(0, min(frame_h, (by2 - pad_y) / scale))

            class_id = int(raw_class_id)
            coco_class = COCO_CLASSES[class_id] if 0 <= class_id < len(COCO_CLASSES) else "unknown"
            detections.append(YoloDetection(
                coco_class=coco_class,
                confidence=float(confidence),
                bbox=BoundingBox(x1=int(fx1), y1=int(fy1), x2=int(fx2), y2=int(fy2), label=coco_class),
            ))
        return detections


_shared_lock = threading.Lock()
_shared: "YoloDetector | None" = None


def shared_yolo() -> "YoloDetector":
    """One YOLO model per box, shared by every camera.

    The detector holds no per-camera state and onnxruntime's
    InferenceSession.run is thread-safe, so N cameras need one copy of the
    weights in RAM, not N.
    """
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = YoloDetector()
        return _shared

