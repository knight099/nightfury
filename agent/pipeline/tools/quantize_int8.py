"""INT8 versions of the YOLO models, and the check that they still find people.

    python -m tools.quantize_int8 models/yolo26n.onnx videos/*.mp4
    python -m tools.quantize_int8 models/yolo26n-pose.onnx videos/*.mp4 --kind pose

Static quantisation (onnxruntime, QOperator, per-channel weights) of the
convolutions only; the detection head (``/model.23/``) stays float: quantising
it lost 15% of the boxes. Calibration frames come
from the given videos or images: use footage from the site's own cameras
(day and night) when there is some, since the activation ranges are taken
from it. The result lands beside the model as ``<name>.int8.onnx``, which
``YOLO_PRECISION=int8`` picks up.

It then runs both models on held-out frames (not the calibration ones) and
prints, for detections at or above ``--conf``: how many float boxes the INT8
model also finds (IoU >= 0.5, same class), how many it adds, the confidence
drift on matched boxes and the time per frame. ``--min-recall`` (default
0.95) fails the run, and removes the file, when INT8 misses too much.

Needs ``pip install onnx`` (onnxruntime's quantiser uses it).

Measured on a 4-core x86 (AVX-512 VNNI), six public CCTV clips, YOLO26n:
INT8 was *slower* than float in every setting tried (best 41 ms vs 34 ms a
frame; QDQ 40 vs 31; fully quantised QDQ 85 ms and no boxes) and kept 94% of
the float boxes at the escalate floor. onnxruntime's float kernels are
already fast on x86 for a model this small, so leave ``YOLO_PRECISION=fp32``
there. The case for INT8 is ARM boards (Pi 5 / RK3588 dot-product
instructions), where float kernels are slower: run this on the board and
keep the file only if both the recall and the time come out ahead.
"""
from __future__ import annotations

import argparse
import glob
import os
import sys
import time

import cv2
import numpy as np


def _frames(paths: list[str], every: int, limit: int):
    out = []
    for p in paths:
        if p.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            img = cv2.imread(p)
            if img is not None:
                out.append(img)
            continue
        cap = cv2.VideoCapture(p)
        i = 0
        while len(out) < limit * (paths.index(p) + 1):
            ok, f = cap.read()
            if not ok:
                break
            if i % every == 0:
                out.append(f)
            i += 1
        cap.release()
    return out


def _letterbox(frame: np.ndarray, size: int) -> np.ndarray:
    h, w = frame.shape[:2]
    s = min(size / w, size / h)
    nw, nh = int(round(w * s)), int(round(h * s))
    img = cv2.resize(frame, (nw, nh))
    px, py = (size - nw) // 2, (size - nh) // 2
    canvas = np.full((size, size, 3), 114, np.uint8)
    canvas[py:py + nh, px:px + nw] = img
    return (cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0).transpose(2, 0, 1)[None]


def quantize(src: str, dst: str, calib: list[np.ndarray], size: int) -> None:
    from onnxruntime.quantization import (CalibrationDataReader, CalibrationMethod, QuantFormat, QuantType,
                                          quantize_static)
    from onnxruntime.quantization.shape_inference import quant_pre_process

    class Reader(CalibrationDataReader):
        def __init__(self, name):
            self.it = iter([{name: _letterbox(f, size)} for f in calib])

        def get_next(self):
            return next(self.it, None)

    import onnxruntime as ort
    name = ort.InferenceSession(src, providers=["CPUExecutionProvider"]).get_inputs()[0].name
    pre = dst + ".pre.onnx"
    try:
        quant_pre_process(src, pre, skip_symbolic_shape=True)
    except Exception:  # noqa: BLE001 - pre-processing is an optimisation only
        pre = src
    import onnx
    head = [n.name for n in onnx.load(src).graph.node if n.op_type == "Conv" and "/model.23/" in n.name]
    quantize_static(
        pre, dst, Reader(name),
        quant_format=QuantFormat.QOperator,
        nodes_to_exclude=head,
        activation_type=QuantType.QUInt8,
        weight_type=QuantType.QInt8,
        per_channel=True,
        op_types_to_quantize=["Conv"],
        calibrate_method=CalibrationMethod.MinMax,
        extra_options={"ActivationSymmetric": False, "WeightSymmetric": True},
    )
    if pre != src and os.path.exists(pre):
        os.remove(pre)


def _iou(a, b) -> float:
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2, y2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def compare(fp32: str, int8: str, frames: list[np.ndarray], kind: str, conf: float) -> dict:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from nwaccel import inference
    nw = inference()
    if nw is None:
        raise SystemExit("needs nwframe (the Rust engine) to run both models")
    a = nw.Detector(fp32, kind, max_batch=1)
    b = nw.Detector(int8, kind, max_batch=1)
    for f in frames[:3]:
        a.detect(f), b.detect(f)
    ta = tb = 0.0
    found = missed = extra = 0
    drift = []
    for f in frames:
        t = time.perf_counter()
        ra = a.detect(f)
        ta += time.perf_counter() - t
        t = time.perf_counter()
        rb = b.detect(f)
        tb += time.perf_counter() - t
        cls = (lambda r: r[5]) if kind == "detect" else (lambda r: 0)
        ra = [r for r in ra if r[4] >= conf]
        rb_all = list(rb)
        used = set()
        for r in ra:
            best, bi = 0.0, -1
            for j, q in enumerate(rb_all):
                if j in used or cls(q) != cls(r) or q[4] < conf * 0.8:
                    continue
                v = _iou(r, q)
                if v > best:
                    best, bi = v, j
            if best >= 0.5:
                used.add(bi)
                found += 1
                drift.append(abs(float(rb_all[bi][4]) - float(r[4])))
            else:
                missed += 1
        extra += sum(1 for j, q in enumerate(rb_all) if j not in used and q[4] >= conf)
    n = len(frames)
    total = found + missed
    return {
        "frames": n, "fp32_boxes": total, "recall": found / total if total else 1.0,
        "missed": missed, "added": extra,
        "conf_drift_mean": float(np.mean(drift)) if drift else 0.0,
        "conf_drift_p95": float(np.percentile(drift, 95)) if drift else 0.0,
        "fp32_ms": ta * 1000 / n, "int8_ms": tb * 1000 / n,
        "fp32_mb": os.path.getsize(fp32) / 1e6, "int8_mb": os.path.getsize(int8) / 1e6,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("model")
    ap.add_argument("footage", nargs="+", help="videos or images (globs allowed)")
    ap.add_argument("--kind", choices=["detect", "pose"], default="detect")
    ap.add_argument("--out", help="default: <model>.int8.onnx")
    ap.add_argument("--size", type=int, default=640)
    ap.add_argument("--calib-frames", type=int, default=24, help="per video")
    ap.add_argument("--eval-frames", type=int, default=40, help="per video")
    ap.add_argument("--conf", type=float, default=0.35, help="boxes compared (the escalate floor)")
    ap.add_argument("--min-recall", type=float, default=0.95)
    args = ap.parse_args()

    paths = sorted({p for g in args.footage for p in glob.glob(g)})
    if not paths:
        raise SystemExit("no footage")
    out = args.out or args.model.replace(".onnx", ".int8.onnx")
    every = 7
    frames = _frames(paths, every, args.calib_frames + args.eval_frames)
    calib = frames[0::3][: args.calib_frames * len(paths)]
    held = [f for i, f in enumerate(frames) if i % 3 != 0][: args.eval_frames * len(paths)]
    print(f"calibrating on {len(calib)} frames, checking on {len(held)}", flush=True)
    quantize(args.model, out, calib, args.size)
    r = compare(args.model, out, held, args.kind, args.conf)
    print(" ".join(f"{k}={v:.4f}" if isinstance(v, float) else f"{k}={v}" for k, v in r.items()))
    if r["recall"] < args.min_recall:
        os.remove(out)
        print(f"INT8 recall {r['recall']:.3f} < {args.min_recall}: {out} removed")
        return 1
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
