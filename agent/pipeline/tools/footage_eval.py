"""Replay recorded footage through the box's own detection stages and score them.

    python -m tools.footage_eval video.mp4 [more.mp4 ...] [--fps 5] [--json out.json]

Per video, on CPU, with the same code the box runs:

* YOLO gate: frames with a person, person boxes, ms per frame.
* ByteTrack: person tracks (what footfall and pose tracking see).
* Re-identification (``reid.py``): every track's crops are described.
  Tracks stand in for identity: two crops of the same track at least
  ``--gap`` seconds apart are the same person (positives); two tracks in the
  same frame are different people (negatives). Reported: how many positives
  clear REID_MIN_SCORE (recall), how many negatives do (false matches), and
  the threshold where the two error rates meet.

A track that ByteTrack splits makes a few positives look like negatives
never; a track that swaps people makes a few positives wrong. Both are rare
on short gaps, so the numbers are an estimate, not ground truth. Still far
better than the synthetic crops the thresholds were first set on.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
from collections import defaultdict

import cv2
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from reid import MIN_H, MIN_W, get_describer  # noqa: E402
from sv_vendor import ByteTrack, Detections  # noqa: E402
from yolo_detector import YoloDetector  # noqa: E402

MIN_SCORE = float(os.environ.get("REID_MIN_SCORE", 0.88))
STRONG = float(os.environ.get("REID_STRONG_SCORE", 0.93))


def frames(path: str, fps: float, width: int):
    cap = cv2.VideoCapture(path)
    src = cap.get(cv2.CAP_PROP_FPS) or 25.0
    step = max(1, round(src / fps))
    i = 0
    while True:
        ok, f = cap.read()
        if not ok:
            break
        if i % step == 0:
            if f.shape[1] > width:  # the pipeline decodes to <=720p
                f = cv2.resize(f, (width, round(f.shape[0] * width / f.shape[1])), interpolation=cv2.INTER_AREA)
            yield i / src, f
        i += 1
    cap.release()


def evaluate(path: str, fps: float, gap: float, width: int, conf: float, yolo: YoloDetector) -> dict:
    desc = get_describer()
    tracker = ByteTrack(frame_rate=round(fps), lost_track_buffer=round(fps * 2))
    crops: dict[int, list[tuple[float, np.ndarray]]] = defaultdict(list)
    together: set[tuple[int, int]] = set()
    n = with_person = boxes = 0
    ms = []
    for t, f in frames(path, fps, width):
        n += 1
        t0 = time.perf_counter()
        dets = yolo.detect(f) or []
        ms.append((time.perf_counter() - t0) * 1000)
        people = [d for d in dets if d.coco_class == "person" and d.confidence >= conf]
        if not people:
            tracker.update_with_detections(Detections.empty())
            continue
        with_person += 1
        boxes += len(people)
        xyxy = np.array([[d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2] for d in people], np.float32)
        tracked = tracker.update_with_detections(Detections(
            xyxy=xyxy, confidence=np.array([d.confidence for d in people], np.float32),
            class_id=np.zeros(len(people), int)))
        ids = []
        for (x1, y1, x2, y2), tid in zip(tracked.xyxy.astype(int), tracked.tracker_id):
            x1, y1 = max(0, x1), max(0, y1)
            if x2 - x1 < MIN_W or y2 - y1 < MIN_H:
                continue
            crops[int(tid)].append((t, desc.vector(f[y1:y2, x1:x2])))
            ids.append(int(tid))
        together.update(itertools.combinations(sorted(set(ids)), 2))

    pos, neg = [], []
    for samples in crops.values():
        samples = samples[:: max(1, len(samples) // 40)]  # bound the pair count
        for (ta, va), (tb, vb) in itertools.combinations(samples, 2):
            if abs(ta - tb) >= gap:
                pos.append(float(va @ vb))
    for a, b in together:
        sa, sb = crops[a][:: max(1, len(crops[a]) // 10)], crops[b][:: max(1, len(crops[b]) // 10)]
        neg.extend(float(va @ vb) for (_, va), (_, vb) in itertools.product(sa, sb))

    def share(xs, th):
        return round(sum(x >= th for x in xs) / len(xs), 3) if xs else None

    eer = None
    if pos and neg:
        best = min(np.linspace(0.0, 0.999, 1000), key=lambda th: abs((1 - share(pos, th)) - share(neg, th)))
        eer = {"threshold": round(float(best), 3), "error": round(1 - share(pos, best), 3)}
    return {
        "_pos": pos, "_neg": neg,
        "video": os.path.basename(path), "frames": n, "frames_with_person": with_person, "person_boxes": boxes,
        "yolo_ms_p50": round(float(np.median(ms)), 1) if ms else None,
        "tracks": len(crops), "tracks_over_2s": sum(1 for s in crops.values() if s[-1][0] - s[0][0] >= 2),
        "reid": {
            "model": desc.model, "positives": len(pos), "negatives": len(neg),
            "same_person_median": round(float(np.median(pos)), 3) if pos else None,
            "different_people_median": round(float(np.median(neg)), 3) if neg else None,
            f"recall_at_{MIN_SCORE}": share(pos, MIN_SCORE),
            f"false_match_at_{MIN_SCORE}": share(neg, MIN_SCORE),
            f"false_match_at_{STRONG}": share(neg, STRONG),
            "equal_error": eer,
        },
    }


def suggest(pos_by_video: list[list[float]], neg_by_video: list[list[float]]) -> dict:
    """Thresholds for this descriptor, every video weighted the same (one busy
    clip must not decide them): ``min_score`` lets through at most 5% of
    different-people pairs, ``strong`` at most 1%, and ``rule_out`` is the
    score that 95% of same-person pairs clear: below it, journeys treat a
    candidate as somebody else."""
    pos = [np.array(p) for p in pos_by_video if p]
    neg = [np.array(n) for n in neg_by_video if n]
    if not pos or not neg:
        return {}
    grid = np.round(np.linspace(0.0, 0.999, 1000), 3)

    def mean_share(groups, th):
        return float(np.mean([(g >= th).mean() for g in groups]))

    false = np.array([mean_share(neg, th) for th in grid])
    recall = np.array([mean_share(pos, th) for th in grid])
    first = lambda mask: float(grid[np.argmax(mask)]) if mask.any() else None  # noqa: E731
    out = {"min_score": first(false <= 0.05), "strong": first(false <= 0.01)}
    out["rule_out"] = float(grid[np.where(recall >= 0.95)[0].max()]) if (recall >= 0.95).any() else 0.0
    for k in ("min_score", "strong"):
        if out[k] is not None:
            out[f"recall_at_{k}"] = round(mean_share(pos, out[k]), 3)
    out["false_match_at_rule_out"] = round(mean_share(neg, out["rule_out"]), 3)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--fps", type=float, default=5.0, help="sampling rate (pipeline ACTIVE state is 5)")
    ap.add_argument("--gap", type=float, default=2.0, help="seconds between two crops of one track to count")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--conf", type=float, default=0.5, help="person confidence to keep")
    ap.add_argument("--json")
    a = ap.parse_args()
    yolo = YoloDetector()
    if not yolo.available:
        sys.exit("YOLO model missing (YOLO_MODEL_PATH)")
    results = [evaluate(v, a.fps, a.gap, a.width, a.conf, yolo) for v in a.videos]
    pooled = suggest([r.pop("_pos") for r in results], [r.pop("_neg") for r in results])
    for r in results:
        print(json.dumps(r))
    print(json.dumps({"pooled": pooled}))
    results.append({"pooled": pooled})
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(results, fh, indent=2)


if __name__ == "__main__":
    main()
