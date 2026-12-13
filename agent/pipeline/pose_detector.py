import cv2
import logging
import threading
import math
import numpy as np
from dataclasses import dataclass, field

from config import config
from models import BoundingBox
from nwaccel import inference, model_file, ort_providers, rust

logger = logging.getLogger(__name__)

# COCO-17 keypoint order, as emitted by YOLO26n-pose (same order as YOLOv8-pose).
KEYPOINT_NAMES = [
    "nose", "left_eye", "right_eye", "left_ear", "right_ear",
    "left_shoulder", "right_shoulder", "left_elbow", "right_elbow",
    "left_wrist", "right_wrist", "left_hip", "right_hip",
    "left_knee", "right_knee", "left_ankle", "right_ankle",
]
KP = {name: i for i, name in enumerate(KEYPOINT_NAMES)}

POSE_LABELS = {"standing", "bending", "crouching", "sitting", "reaching", "unknown"}

STANDING_LEG_ANGLE_DEG = 160.0
CROUCHING_LEG_ANGLE_DEG = 120.0
SITTING_LEG_ANGLE_MIN_DEG = 70.0
SITTING_LEG_ANGLE_MAX_DEG = 110.0
BENDING_TORSO_TILT_DEG = 45.0
REACHING_WRIST_ABOVE_SHOULDER_RATIO = 0.05  # fraction of frame-independent bbox height


@dataclass
class PersonPose:
    bbox: BoundingBox
    keypoints: list  # list[tuple[float, float, float]], (x, y, confidence) x 17, COCO order
    label: str = "unknown"
    # person_down.is_lying at pose_keypoint_confidence, filled in by the
    # Rust engine (None = work it out in Python).
    lying: bool | None = None


def _kp(keypoints, name, min_confidence):
    x, y, c = keypoints[KP[name]]
    if c < min_confidence:
        return None
    return (x, y)


def _angle_deg(a, b, c) -> float | None:
    """Angle ABC at vertex b, in degrees. a, b, c are (x, y) tuples."""
    v1 = (a[0] - b[0], a[1] - b[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    n1 = math.hypot(*v1)
    n2 = math.hypot(*v2)
    if n1 < 1e-6 or n2 < 1e-6:
        return None
    cos_angle = (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)
    cos_angle = max(-1.0, min(1.0, cos_angle))
    return math.degrees(math.acos(cos_angle))


def _leg_angles(keypoints, min_confidence) -> list:
    angles = []
    for side in ("left", "right"):
        hip = _kp(keypoints, f"{side}_hip", min_confidence)
        knee = _kp(keypoints, f"{side}_knee", min_confidence)
        ankle = _kp(keypoints, f"{side}_ankle", min_confidence)
        if hip and knee and ankle:
            angle = _angle_deg(hip, knee, ankle)
            if angle is not None:
                angles.append(angle)
    return angles


def _torso_tilt_deg(keypoints, min_confidence) -> float | None:
    l_sh = _kp(keypoints, "left_shoulder", min_confidence)
    r_sh = _kp(keypoints, "right_shoulder", min_confidence)
    l_hip = _kp(keypoints, "left_hip", min_confidence)
    r_hip = _kp(keypoints, "right_hip", min_confidence)
    shoulders = [p for p in (l_sh, r_sh) if p]
    hips = [p for p in (l_hip, r_hip) if p]
    if not shoulders or not hips:
        return None
    sx = sum(p[0] for p in shoulders) / len(shoulders)
    sy = sum(p[1] for p in shoulders) / len(shoulders)
    hx = sum(p[0] for p in hips) / len(hips)
    hy = sum(p[1] for p in hips) / len(hips)
    dx, dy = hx - sx, hy - sy
    if abs(dx) < 1e-6 and abs(dy) < 1e-6:
        return None
    return math.degrees(math.atan2(abs(dx), abs(dy)))


def _is_reaching(keypoints, min_confidence) -> bool:
    l_sh = _kp(keypoints, "left_shoulder", min_confidence)
    r_sh = _kp(keypoints, "right_shoulder", min_confidence)
    l_hip = _kp(keypoints, "left_hip", min_confidence)
    r_hip = _kp(keypoints, "right_hip", min_confidence)
    shoulders = [p for p in (l_sh, r_sh) if p]
    hips = [p for p in (l_hip, r_hip) if p]
    if not shoulders or not hips:
        return False
    shoulder_y = sum(p[1] for p in shoulders) / len(shoulders)
    torso_height = abs(
        (sum(p[1] for p in hips) / len(hips)) - shoulder_y
    ) or 1.0

    for side in ("left", "right"):
        wrist = _kp(keypoints, f"{side}_wrist", min_confidence)
        if wrist is None:
            continue
        # A wrist meaningfully above shoulder height (smaller y = higher in image).
        if (shoulder_y - wrist[1]) > REACHING_WRIST_ABOVE_SHOULDER_RATIO * torso_height * 2:
            return True
    return False


def classify_pose(keypoints, min_confidence: float = 0.3) -> str:
    """Classify a person's pose from 17 COCO keypoints using geometric heuristics.

    keypoints: list of 17 (x, y, confidence) tuples, COCO order (see KEYPOINT_NAMES).
    Priority order avoids ambiguous double-fires: reaching > bending > crouching > sitting > standing.
    Returns "unknown" if no rule has enough visible keypoints to fire.
    """
    nw = rust()
    if nw is not None and len(keypoints) == NUM_KEYPOINTS:
        return nw.classify_pose([tuple(map(float, k)) for k in keypoints], float(min_confidence))
    if _is_reaching(keypoints, min_confidence):
        return "reaching"

    tilt = _torso_tilt_deg(keypoints, min_confidence)
    if tilt is not None and tilt > BENDING_TORSO_TILT_DEG:
        return "bending"

    leg_angles = _leg_angles(keypoints, min_confidence)
    if leg_angles:
        best = max(leg_angles)
        if best < CROUCHING_LEG_ANGLE_DEG:
            return "crouching"
        if SITTING_LEG_ANGLE_MIN_DEG <= best <= SITTING_LEG_ANGLE_MAX_DEG:
            return "sitting"
        if best > STANDING_LEG_ANGLE_DEG:
            return "standing"

    return "unknown"


POSE_NMS_SCORE_THRESHOLD = 0.25
POSE_NMS_IOU_THRESHOLD = 0.45
NUM_KEYPOINTS = 17


class PoseDetector:
    """ONNX-based YOLO26n-pose inference (raw/non-end2end export — see CLAUDE.md), CPU-only,
    fail-soft if the model is unavailable."""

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
                    model_file(config.pose_model_path), "pose", input_size=config.pose_input_size,
                    max_batch=config.yolo_max_batch, provider=config.inference_provider,
                    score_threshold=POSE_NMS_SCORE_THRESHOLD, iou_threshold=POSE_NMS_IOU_THRESHOLD,
                    keypoint_confidence=config.pose_keypoint_confidence,
                )
                self.available = True
                self.backend = "rust"
                logger.info(f"Pose model loaded from {config.pose_model_path} (Rust engine, {self.engine.provider})")
                return
            except Exception as e:
                logger.warning(f"Rust pose engine failed ({e}); using onnxruntime from Python")
        try:
            import onnxruntime as ort
            self.session = ort.InferenceSession(
                model_file(config.pose_model_path), providers=ort_providers()
            )
            self.input_name = self.session.get_inputs()[0].name
            self.available = True
            logger.info(f"Pose model loaded from {config.pose_model_path}")
        except Exception as e:
            logger.error(
                f"Pose model failed to load ({e}); pose/sequence tracking disabled "
                "for cameras with a step_sequence configured"
            )

    def detect(self, frame):
        if not self.available:
            return []
        if self.engine is not None:
            try:
                rows = self.engine.detect(frame)
            except Exception as e:
                logger.warning(f"Pose inference failed: {e}")
                return None
            labels = rust().POSE_LABELS
            return [
                PersonPose(
                    bbox=BoundingBox(x1=int(r[0]), y1=int(r[1]), x2=int(r[2]), y2=int(r[3]), label="person"),
                    keypoints=[(float(r[5 + k * 3]), float(r[6 + k * 3]), float(r[7 + k * 3])) for k in range(NUM_KEYPOINTS)],
                    label=labels[int(r[5 + NUM_KEYPOINTS * 3])],
                    lying=bool(r[6 + NUM_KEYPOINTS * 3]),
                )
                for r in rows
            ]
        size = config.pose_input_size
        letterboxed, scale, pad_x, pad_y = self._letterbox(frame, size)
        blob = self._preprocess(letterboxed)

        try:
            outputs = self.session.run(None, {self.input_name: blob})
        except Exception as e:
            logger.warning(f"Pose inference failed: {e}")
            return None

        return self._postprocess(outputs[0], frame.shape, scale, pad_x, pad_y)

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

    def _postprocess(self, output, frame_shape, scale, pad_x, pad_y):
        # output shape: (1, 56, N) -> (N, 56): 4 bbox (cx,cy,w,h) + 1 person-conf + 17*3 keypoints
        preds = output[0].transpose(1, 0)
        boxes_cxcywh = preds[:, :4]
        confidences = preds[:, 4]
        kpts_raw = preds[:, 5:].reshape(-1, NUM_KEYPOINTS, 3)

        keep = confidences >= POSE_NMS_SCORE_THRESHOLD
        boxes_cxcywh = boxes_cxcywh[keep]
        confidences = confidences[keep]
        kpts_raw = kpts_raw[keep]

        if len(boxes_cxcywh) == 0:
            return []

        x1 = boxes_cxcywh[:, 0] - boxes_cxcywh[:, 2] / 2
        y1 = boxes_cxcywh[:, 1] - boxes_cxcywh[:, 3] / 2
        nms_boxes = np.stack([x1, y1, boxes_cxcywh[:, 2], boxes_cxcywh[:, 3]], axis=1)

        indices = cv2.dnn.NMSBoxes(
            nms_boxes.tolist(), confidences.tolist(),
            POSE_NMS_SCORE_THRESHOLD, POSE_NMS_IOU_THRESHOLD,
        )
        if len(indices) == 0:
            return []
        indices = np.array(indices).flatten()

        frame_h, frame_w = frame_shape[0], frame_shape[1]

        def rescale_point(x, y):
            fx = max(0, min(frame_w, (x - pad_x) / scale))
            fy = max(0, min(frame_h, (y - pad_y) / scale))
            return fx, fy

        poses = []
        for i in indices:
            bx1, by1, bw, bh = nms_boxes[i]
            bx2, by2 = bx1 + bw, by1 + bh
            fx1, fy1 = rescale_point(bx1, by1)
            fx2, fy2 = rescale_point(bx2, by2)

            keypoints = []
            for kx, ky, kc in kpts_raw[i]:
                rx, ry = rescale_point(kx, ky)
                keypoints.append((float(rx), float(ry), float(kc)))

            bbox = BoundingBox(x1=int(fx1), y1=int(fy1), x2=int(fx2), y2=int(fy2), label="person")
            label = classify_pose(keypoints, config.pose_keypoint_confidence)
            poses.append(PersonPose(bbox=bbox, keypoints=keypoints, label=label))
        return poses


_shared_lock = threading.Lock()
_shared: "PoseDetector | None" = None


def shared_pose() -> "PoseDetector":
    """One pose model per box, shared by every camera (see shared_yolo)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = PoseDetector()
        return _shared

