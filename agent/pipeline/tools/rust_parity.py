"""Rust stages vs the Python ones, on a video file.

For every Nth frame: YOLO detections and poses from both backends (matched
by IoU), then ByteTrack ids, line counts, zone membership and re-ID vectors
fed the same inputs, plus the time each side took.

    python -m tools.rust_parity video.mp4 [--every 5] [--frames 200]
"""
from __future__ import annotations

import argparse
import json
import time

import cv2
import numpy as np


def iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / u if u > 0 else 0.0


def match(pa, pb, thr=0.9):
    used, hits, conf_diff = set(), 0, []
    for a in pa:
        best, bi = 0.0, -1
        for i, b in enumerate(pb):
            if i not in used and (v := iou(a[0], b[0])) > best:
                best, bi = v, i
        if best >= thr:
            used.add(bi)
            hits += 1
            conf_diff.append(abs(a[1] - pb[bi][1]))
    return hits, conf_diff


def frames(path, every, limit):
    cap = cv2.VideoCapture(path)
    i = n = 0
    while n < limit:
        ok, f = cap.read()
        if not ok:
            break
        if i % every == 0:
            if f.shape[1] != 1280:
                f = cv2.resize(f, (1280, 720))
            yield f
            n += 1
        i += 1


def run(path: str, every: int, limit: int) -> dict:
    import nwaccel
    import pose_detector
    import reid
    import yolo_detector
    from config import config
    from footfall import CountingLine, FootfallCounter
    from person_tracker import PersonTracker

    vids = list(frames(path, every, limit))
    out = {"video": path.rsplit("/", 1)[-1], "frames": len(vids)}

    def backends(mod_cls):
        config.rust_stages = "auto"
        r = mod_cls()
        config.rust_stages = "off"
        p = mod_cls()
        config.rust_stages = "auto"
        return r, p

    yr, yp = backends(yolo_detector.YoloDetector)
    pr, pp = backends(pose_detector.PoseDetector)
    assert yr.backend == "rust" and yp.backend == "python"
    stats = {"yolo": [0, 0, 0, []], "pose": [0, 0, 0, []]}
    times = {"yolo_rust": 0.0, "yolo_py": 0.0, "pose_rust": 0.0, "pose_py": 0.0, "reid_rust": 0.0, "reid_py": 0.0}
    labels_same = labels_n = 0
    dets_per_frame = []
    cos = []
    for f in vids:
        t = time.perf_counter(); a = yr.detect(f); times["yolo_rust"] += time.perf_counter() - t
        t = time.perf_counter(); b = yp.detect(f); times["yolo_py"] += time.perf_counter() - t
        ka = [((d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2), d.confidence) for d in a if d.coco_class == "person"]
        kb = [((d.bbox.x1, d.bbox.y1, d.bbox.x2, d.bbox.y2), d.confidence) for d in b if d.coco_class == "person"]
        h, cd = match(ka, kb)
        s = stats["yolo"]; s[0] += len(ka); s[1] += len(kb); s[2] += h; s[3] += cd
        dets_per_frame.append([d.bbox for d in b if d.coco_class == "person"])
        t = time.perf_counter(); pa = pr.detect(f); times["pose_rust"] += time.perf_counter() - t
        t = time.perf_counter(); pb = pp.detect(f); times["pose_py"] += time.perf_counter() - t
        h, cd = match([((q.bbox.x1, q.bbox.y1, q.bbox.x2, q.bbox.y2), 0.0) for q in pa],
                      [((q.bbox.x1, q.bbox.y1, q.bbox.x2, q.bbox.y2), 0.0) for q in pb])
        s = stats["pose"]; s[0] += len(pa); s[1] += len(pb); s[2] += h
        for q in pa:
            for r in pb:
                if iou((q.bbox.x1, q.bbox.y1, q.bbox.x2, q.bbox.y2), (r.bbox.x1, r.bbox.y1, r.bbox.x2, r.bbox.y2)) >= 0.9:
                    labels_n += 1
                    labels_same += q.label == r.label
                    break
        for d in b:
            if d.coco_class != "person":
                continue
            crop = f[d.bbox.y1:d.bbox.y2, d.bbox.x1:d.bbox.x2]
            if crop.shape[0] < 28 or crop.shape[1] < 12:
                continue
            t = time.perf_counter(); va = reid.stripes_vector(crop); times["reid_rust"] += time.perf_counter() - t
            t = time.perf_counter(); vb = reid.stripes_vector_py(crop); times["reid_py"] += time.perf_counter() - t
            cos.append(float(np.dot(va, vb)))
    for k, (na, nb, h, cd) in stats.items():
        out[k] = {"rust": na, "python": nb, "matched_iou90": h,
                  "agreement": round(2 * h / (na + nb), 4) if na + nb else 1.0,
                  "max_conf_diff": round(max(cd), 4) if cd else 0.0}
    out["pose"]["label_agreement"] = round(labels_same / labels_n, 4) if labels_n else 1.0
    out["reid_cosine_min"] = round(min(cos), 5) if cos else None
    out["reid_cosine_mean"] = round(float(np.mean(cos)), 5) if cos else None
    out["reid_crops"] = len(cos)

    # Tracking + counting on identical (Python) detections.
    h, w = vids[0].shape[:2]
    line = CountingLine("mid", 0, h // 2, w, h // 2)
    config.rust_stages = "auto"; fr = FootfallCounter([line]); tr = PersonTracker(0.3, 2.0, dict)
    config.rust_stages = "off"; fp = FootfallCounter([line]); tp = PersonTracker(0.3, 2.0, dict)
    config.rust_stages = "auto"
    same_ids = total = 0
    t_r = t_p = 0.0
    from pose_detector import PersonPose
    for i, boxes in enumerate(dets_per_frame):
        poses = [PersonPose(bbox=b, keypoints=[(0.0, 0.0, 0.0)] * 17) for b in boxes]
        t = time.perf_counter(); fr.update(boxes, i); ra = tr.update(poses, i * 0.2); t_r += time.perf_counter() - t
        t = time.perf_counter(); fp.update(boxes, i); rb = tp.update(poses, i * 0.2); t_p += time.perf_counter() - t
        ia = sorted((x.track_id, x.pose.bbox.x1) for x in ra)
        ib = sorted((x.track_id, x.pose.bbox.x1) for x in rb)
        total += 1
        same_ids += ia == ib
    out["tracking"] = {"frames_identical": round(same_ids / total, 4) if total else 1.0,
                       "footfall_rust": fr.drain(), "footfall_python": fp.drain(),
                       "ms_per_frame_rust": round(1000 * t_r / max(1, total), 3),
                       "ms_per_frame_python": round(1000 * t_p / max(1, total), 3)}
    n = max(1, len(vids))
    out["ms_per_frame"] = {k: round(1000 * v / (n if not k.startswith("reid") else max(1, len(cos))), 2) for k, v in times.items()}
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("videos", nargs="+")
    p.add_argument("--every", type=int, default=5)
    p.add_argument("--frames", type=int, default=200)
    a = p.parse_args()
    for v in a.videos:
        print(json.dumps(run(v, a.every, a.frames)))


if __name__ == "__main__":
    main()
