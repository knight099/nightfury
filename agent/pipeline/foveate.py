"""Variable-resolution (foveated) frames for the Phase 0 evaluation.

See docs/superpowers/specs/2026-08-20-foveated-sampling-design.md. NOT wired
into the pipeline: the spec gates any pipeline change on the offline
four-arm evaluation in tools/foveation_eval.py, and this module supplies its
arms. Pure numpy/OpenCV.

The warp is radial about a fixation and keeps direction, so each ray from
the fixation maps onto itself. Along a ray whose distance to the frame edge
is ``R_in`` in the source and ``R_out = R_in / s`` in the canvas (``s`` =
source/canvas scale):

    r_in(r_out) = R_in * (exp(k * r_out / R_out) - 1) / (exp(k) - 1)
    r_out(r_in) = (R_out / k) * ln(1 + (r_in / R_in) * (exp(k) - 1))

The frame edge maps to the canvas edge, so nothing is cut off; the fixation
gets ``(exp(k)-1)/k`` times the uniform pixel density; ``k -> 0`` is a plain
resize, so the uniform arm is the same code with k = 0.
"""
from dataclasses import dataclass
from functools import lru_cache
import math

import cv2
import numpy as np

K_EPS = 1e-6


def _edge_distance(fx, fy, dx, dy, w, h):
    """Distance from (fx, fy) to the [0,w]x[0,h] border along unit (dx, dy). Vectorised."""
    with np.errstate(divide="ignore", invalid="ignore"):
        tx = np.where(dx > 0, (w - fx) / dx, np.where(dx < 0, -fx / dx, np.inf))
        ty = np.where(dy > 0, (h - fy) / dy, np.where(dy < 0, -fy / dy, np.inf))
    return np.minimum(tx, ty)


def _r_in(r_out, R_out, R_in, k):
    if k < K_EPS:
        return r_out / R_out * R_in
    return R_in * (np.exp(k * r_out / R_out) - 1) / math.expm1(k)


def _r_out(r_in, R_in, R_out, k):
    if k < K_EPS:
        return r_in / R_in * R_out
    return (R_out / k) * np.log1p((r_in / R_in) * math.expm1(k))


@dataclass(frozen=True)
class WarpMap:
    """Forward warp plus its exact inverse for one (fixation, sizes, k)."""

    fixation: tuple[float, float]   # source pixels
    source_size: tuple[int, int]    # (w, h)
    canvas_size: tuple[int, int]    # (w, h)
    k: float

    @property
    def scale(self) -> float:
        return self.source_size[0] / self.canvas_size[0]

    @property
    def canvas_fixation(self) -> tuple[float, float]:
        sw, sh = self.source_size
        cw, ch = self.canvas_size
        return self.fixation[0] * cw / sw, self.fixation[1] * ch / sh

    def _map(self, x, y, to_source: bool):
        x, y = np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64)
        sw, sh = self.source_size
        cw, ch = self.canvas_size
        fx, fy = self.fixation
        cfx, cfy = self.canvas_fixation
        ox, oy, ow, oh = (cfx, cfy, cw, ch) if to_source else (fx, fy, sw, sh)
        dx, dy = x - ox, y - oy
        r = np.hypot(dx, dy)
        safe = np.where(r > 0, r, 1.0)
        ux, uy = dx / safe, dy / safe
        R_src = _edge_distance(fx, fy, ux, uy, sw, sh)
        R_can = _edge_distance(cfx, cfy, ux, uy, cw, ch)
        R_src = np.where(np.isfinite(R_src) & (R_src > 0), R_src, 1.0)
        R_can = np.where(np.isfinite(R_can) & (R_can > 0), R_can, 1.0)
        if to_source:
            rr = _r_in(r, R_can, R_src, self.k)
            return fx + ux * rr * (r > 0), fy + uy * rr * (r > 0)
        rr = _r_out(r, R_src, R_can, self.k)
        return cfx + ux * rr * (r > 0), cfy + uy * rr * (r > 0)

    def to_source(self, x, y):
        """Canvas pixel -> source pixel."""
        return self._map(x, y, to_source=True)

    def to_canvas(self, x, y):
        """Source pixel -> canvas pixel."""
        return self._map(x, y, to_source=False)

    def bbox_to_source(self, x1, y1, x2, y2) -> tuple[int, int, int, int]:
        """A canvas rectangle is not a rectangle in the source: map the 4
        corners and 4 edge midpoints, take their bounding box."""
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        xs = np.array([x1, x2, x2, x1, mx, x2, mx, x1])
        ys = np.array([y1, y1, y2, y2, y1, my, y2, my])
        sx, sy = self.to_source(xs, ys)
        sw, sh = self.source_size
        return (int(max(0, math.floor(sx.min()))), int(max(0, math.floor(sy.min()))),
                int(min(sw, math.ceil(sx.max()))), int(min(sh, math.ceil(sy.max()))))


def canvas_for_density(source_size: tuple[int, int], density: float) -> tuple[int, int]:
    """Canvas with ``density`` of the source's pixel count, same aspect."""
    s = math.sqrt(max(min(density, 1.0), 1e-4))
    return max(8, round(source_size[0] * s)), max(8, round(source_size[1] * s))


def build_warp(source_size, canvas_size, fixation, k: float, grid: int = 32) -> WarpMap:
    """Fixation quantised to ``grid`` px so remap tables are reused."""
    fx = min(max(round(fixation[0] / grid) * grid, 1), source_size[0] - 1)
    fy = min(max(round(fixation[1] / grid) * grid, 1), source_size[1] - 1)
    return WarpMap((float(fx), float(fy)), tuple(source_size), tuple(canvas_size), float(k))


@lru_cache(maxsize=32)
def _remap_tables(wm: WarpMap):
    cw, ch = wm.canvas_size
    gx, gy = np.meshgrid(np.arange(cw, dtype=np.float64) + 0.5, np.arange(ch, dtype=np.float64) + 0.5)
    sx, sy = wm.to_source(gx, gy)
    return (sx - 0.5).astype(np.float32), (sy - 0.5).astype(np.float32)


def apply(frame: np.ndarray, wm: WarpMap) -> np.ndarray:
    map_x, map_y = _remap_tables(wm)
    return cv2.remap(frame, map_x, map_y, interpolation=cv2.INTER_AREA if wm.k < K_EPS else cv2.INTER_LINEAR,
                     borderMode=cv2.BORDER_REPLICATE)


def uniform(frame: np.ndarray, canvas_size) -> np.ndarray:
    return cv2.resize(frame, tuple(canvas_size), interpolation=cv2.INTER_AREA)


def crop(frame: np.ndarray, roi, canvas_size) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Window of the canvas's pixel count centred on ``roi`` at native
    resolution; widened (then downscaled) when the ROI does not fit.
    Returns the image and the source window (x1, y1, x2, y2)."""
    h, w = frame.shape[:2]
    cw, ch = canvas_size
    rx1, ry1, rx2, ry2 = roi
    grow = max(1.0, (rx2 - rx1) / cw, (ry2 - ry1) / ch)
    ww, wh = min(w, round(cw * grow)), min(h, round(ch * grow))
    cx, cy = (rx1 + rx2) / 2, (ry1 + ry2) / 2
    x1 = int(min(max(cx - ww / 2, 0), w - ww))
    y1 = int(min(max(cy - wh / 2, 0), h - wh))
    window = frame[y1:y1 + wh, x1:x1 + ww]
    if window.shape[1] != cw or window.shape[0] != ch:
        window = cv2.resize(window, (cw, ch), interpolation=cv2.INTER_AREA)
    return window, (x1, y1, x1 + ww, y1 + wh)


def choose_fixation(rois, source_size, max_spread: float = 0.35):
    """Fixation from candidate ROIs (area-weighted centroid), or None when
    there are none or they are spread too far apart: one fixation would blur
    away a second intruder, so the caller sends uniform instead."""
    rois = [r for r in rois or [] if r[2] > r[0] and r[3] > r[1]]
    if not rois:
        return None
    areas = np.array([(r[2] - r[0]) * (r[3] - r[1]) for r in rois], dtype=np.float64)
    cx = np.array([(r[0] + r[2]) / 2 for r in rois])
    cy = np.array([(r[1] + r[3]) / 2 for r in rois])
    fx, fy = float((cx * areas).sum() / areas.sum()), float((cy * areas).sum() / areas.sum())
    diag = math.hypot(*source_size)
    spread = float(np.max(np.hypot(cx - fx, cy - fy))) / diag
    if spread > max_spread:
        return None
    return fx, fy


def roi_union(rois):
    rois = list(rois or [])
    if not rois:
        return None
    return (min(r[0] for r in rois), min(r[1] for r in rois), max(r[2] for r in rois), max(r[3] for r in rois))
