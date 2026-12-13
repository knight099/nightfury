"""Appearance vectors for cross-camera person re-identification.

For every person box in an event frame the box computes one L2-normalised
vector; the backend compares vectors from different cameras by cosine
similarity (``backend/app/services/reid.py``). Runs on CPU, per event (not
per frame), so it costs a few milliseconds when something already happened.

Two describers, chosen by ``REID_MODEL_PATH``:

* ``stripes-v2`` (default, no model file): the person box is cut into six
  horizontal stripes (head to feet) on its central 70% (less background).
  Each stripe contributes a hue/saturation histogram (clothing colour),
  a brightness histogram and a gradient-orientation histogram (texture,
  which still works on grey infrared frames). Each part is normalised,
  square-rooted (Hellinger) and weighted, then the whole vector normalised.
  v2 (16x4 hue/saturation bins, was 8x3) lifts same-person recall at a 5%
  false-match rate from 38% to 42% on recorded CCTV
  (``tools/footage_eval.py``, six clips). Its scores are not comparable
  with v1's, hence the new name: the backend only compares like with like.
* ``onnx:<file>``: any person re-ID network exported to ONNX that takes a
  256x128 RGB crop with ImageNet normalisation and returns one feature
  vector (OSNet, ResNet-50 BoT and the like). Much better at telling apart
  people in similar clothes; the file has to be put on the box.

Neither looks at faces or produces a biometric template: the vector describes
what someone is wearing, so it changes when they change clothes.
"""
from __future__ import annotations

import logging
import os

import cv2
import numpy as np

logger = logging.getLogger(__name__)

STRIPES = 6
CROP_W, CROP_H = 64, 128
MIN_W, MIN_H = 12, 28
MAX_PEOPLE = 8
STRIPES_MODEL = "stripes-v2"
_H_BINS, _S_BINS, _V_BINS, _G_BINS = 16, 4, 8, 8
_WEIGHTS = {"colour": 1.0, "light": 0.35, "texture": 0.5}
_MEAN = np.array([0.485, 0.456, 0.406], np.float32)
_STD = np.array([0.229, 0.224, 0.225], np.float32)


def _norm(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-9 else v


class AppearanceDescriber:
    def __init__(self, model_path: str | None = None):
        self._net = None
        self._embedder = None
        self.model = STRIPES_MODEL
        self.backend = "python"
        if model_path:
            self._embedder = _rust_embedder(model_path)
            if self._embedder is not None:
                self.model = f"onnx:{os.path.basename(model_path)}"[:64]
                self.backend = "rust"
                return
            try:
                self._net = cv2.dnn.readNetFromONNX(model_path)
                self.model = f"onnx:{os.path.basename(model_path)}"[:64]
            except Exception as exc:  # noqa: BLE001 — fall back, never stop events
                logger.warning("re-ID model %s failed to load (%s); using %s", model_path, exc, STRIPES_MODEL)

    # -- public ----------------------------------------------------------

    def describe(self, frame: np.ndarray, boxes) -> list[dict]:
        """``boxes``: objects with x1..y2 and label. Returns payload entries
        ``{bbox, model, vector}`` for person boxes large enough to describe."""
        out = []
        h, w = frame.shape[:2]
        rects = []
        for b in boxes:
            if getattr(b, "label", "person") != "person":
                continue
            x1, y1 = max(0, int(b.x1)), max(0, int(b.y1))
            x2, y2 = min(w, int(b.x2)), min(h, int(b.y2))
            if x2 - x1 < MIN_W or y2 - y1 < MIN_H:
                continue
            rects.append([x1, y1, x2, y2])
            if len(rects) >= MAX_PEOPLE:
                break
        if self._embedder is not None and rects:
            # Every crop of the event in one batched run on the shared engine.
            try:
                vecs = self._embedder.embed(frame, np.asarray(rects, np.int64))
            except Exception as exc:  # noqa: BLE001
                logger.debug("re-ID describe failed: %s", exc)
                return []
            return [{"bbox": r, "model": self.model, "vector": [round(float(v), 5) for v in vec]}
                    for r, vec in zip(rects, vecs)]
        for x1, y1, x2, y2 in rects:
            try:
                vec = self.vector(frame[y1:y2, x1:x2])
            except Exception as exc:  # noqa: BLE001
                logger.debug("re-ID describe failed: %s", exc)
                continue
            out.append({"bbox": [x1, y1, x2, y2], "model": self.model,
                        "vector": [round(float(v), 5) for v in vec]})
        return out

    def vector(self, crop: np.ndarray) -> np.ndarray:
        if self._embedder is not None:
            h, w = crop.shape[:2]
            return self._embedder.embed(np.ascontiguousarray(crop), np.array([[0, 0, w, h]], np.int64))[0]
        if self._net is not None:
            return self._onnx(crop)
        return stripes_vector(crop)

    # -- ONNX ------------------------------------------------------------

    def _onnx(self, crop: np.ndarray) -> np.ndarray:
        rgb = cv2.cvtColor(cv2.resize(crop, (128, 256)), cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
        blob = ((rgb - _MEAN) / _STD).transpose(2, 0, 1)[None]
        self._net.setInput(blob)
        return _norm(self._net.forward().reshape(-1).astype(np.float32))


def _rust_embedder(model_path: str):
    """The ONNX re-ID model on nwframe's shared engine (batched crops, the
    same thread pool as YOLO), or None to use OpenCV's dnn module."""
    try:
        from config import config
        from nwaccel import inference
        nw = inference()
        if nw is None or not hasattr(nw, "Embedder"):
            return None
        emb = nw.Embedder(model_path, 256, 128, max_batch=MAX_PEOPLE,
                          provider=config.inference_provider)
        logger.info("re-ID model %s on the Rust engine (%s, %d-d)", model_path, emb.provider, emb.dim)
        return emb
    except ImportError:
        return None
    except Exception as exc:  # noqa: BLE001 — fall back to OpenCV
        logger.warning("re-ID model %s not loadable by the Rust engine (%s); trying OpenCV", model_path, exc)
        return None


def stripes_vector(crop: np.ndarray) -> np.ndarray:
    try:
        from nwaccel import rust
        nw = rust()
    except ImportError:  # tools that import reid without the pipeline config
        nw = None
    if nw is not None and crop.ndim == 3 and crop.shape[2] == 3 and crop.size:
        return nw.stripes_vector(np.ascontiguousarray(crop, dtype=np.uint8))
    return stripes_vector_py(crop)


def stripes_vector_py(crop: np.ndarray) -> np.ndarray:
    img = cv2.resize(crop, (CROP_W, CROP_H), interpolation=cv2.INTER_AREA)
    # Central 70% of the width: the box edges are mostly background.
    m = int(CROP_W * 0.15)
    img = img[:, m:CROP_W - m]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    grey = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gx = cv2.Sobel(grey, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(grey, cv2.CV_32F, 0, 1, ksize=3)
    mag, ang = cv2.cartToPolar(gx, gy, angleInDegrees=True)
    ang = np.mod(ang, 180.0)  # unsigned orientation

    # Pixels near the box's vertical centre line count most: that is where
    # the person is, the sides are background.
    cols = img.shape[1]
    centre = np.exp(-0.5 * ((np.arange(cols) - (cols - 1) / 2) / (cols * 0.25)) ** 2).astype(np.float32)

    colour, light, texture = [], [], []
    rows = np.array_split(np.arange(CROP_H), STRIPES)
    for r in rows:
        s_hsv, s_mag, s_ang = hsv[r], mag[r], ang[r]
        cw = np.broadcast_to(centre, s_hsv.shape[:2]).ravel()
        hue = s_hsv[..., 0].ravel().astype(np.float32)
        sat = s_hsv[..., 1].ravel().astype(np.float32)
        val = s_hsv[..., 2].ravel().astype(np.float32)
        # Colour only where there is colour: weight by saturation x brightness,
        # so grey infrared pixels add nothing here.
        wts = (sat / 255.0) * (val / 255.0) * cw
        hs, _, _ = np.histogram2d(hue, np.minimum(sat, 254), bins=[_H_BINS, _S_BINS],
                                  range=[[0, 180], [0, 255]], weights=wts)
        colour.append(hs.ravel())
        light.append(np.histogram(val, bins=_V_BINS, range=(0, 256), weights=cw)[0].astype(np.float32))
        texture.append(np.histogram(s_ang.ravel(), bins=_G_BINS, range=(0, 180),
                                    weights=s_mag.ravel() * cw)[0].astype(np.float32))

    parts = []
    for name, chunks in (("colour", colour), ("light", light), ("texture", texture)):
        v = np.concatenate(chunks).astype(np.float32)
        s = float(v.sum())
        v = np.sqrt(v / s) if s > 1e-9 else v  # Hellinger: sqrt of the distribution
        parts.append(_norm(v) * _WEIGHTS[name])
    return _norm(np.concatenate(parts))


_describer: AppearanceDescriber | None = None


def get_describer() -> AppearanceDescriber:
    global _describer
    if _describer is None:
        _describer = AppearanceDescriber(os.environ.get("REID_MODEL_PATH") or None)
    return _describer
