"""Compare the Python and Rust (nwframe) per-frame loops.

    python -m tools.frame_loop_bench agreement video.mp4 [...]
    python -m tools.frame_loop_bench stress video.mp4 --cameras 1 4 8 16 --seconds 60 [--yolo]

``agreement``: decodes each video as the box does (1280x720, 10 fps) and runs
``motion_detector.py`` (OpenCV) and nwframe's motion gate on every frame:
how often they agree on "motion", and how the changed shares compare.

``stress``: N cameras, each an FFmpeg process replaying raw 720p frames in
real time at 10 fps (a raw replay costs FFmpeg almost nothing, so the
numbers are the loop's own), each consumed by the real ``frame_source``.
One fresh process per (loop, N). Reported: frames handled per camera against
the 10 fps arriving (keep-up), CPU cores used by the pipeline process (not
FFmpeg), peak RSS, samples handed on, and asyncio event-loop delay (p99 of
how late a 50 ms timer fires: heartbeats, uploads and live view share that
loop). ``--yolo`` also runs the shared YOLO on every sample, as the pipeline
does.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import config  # noqa: E402

W, H, FPS = config.frame_width, config.frame_height, config.max_decode_fps


def decode(path: str, seconds: float | None = None):
    cmd = ["ffmpeg", "-v", "error", "-i", path]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", str(FPS), "-an", "pipe:1"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    size = W * H * 3
    while True:
        raw = p.stdout.read(size)
        if len(raw) != size:
            break
        yield np.frombuffer(raw, np.uint8).reshape(H, W, 3)
    p.wait()


def agreement(videos: list[str]) -> list[dict]:
    import nwframe

    from motion_detector import MotionDetector

    out = []
    for v in videos:
        py, rs = MotionDetector(), nwframe.MotionDetector(config.motion_threshold, config.motion_pixel_threshold)
        n = same = py_hits = rs_hits = 0
        rp, rr = [], []
        tp = tr = 0.0
        for f in decode(v):
            t0 = time.perf_counter()
            a, ra = py.detect(f)
            t1 = time.perf_counter()
            b, rb = rs.detect(f)
            t2 = time.perf_counter()
            tp += t1 - t0
            tr += t2 - t1
            n += 1
            a = bool(a)
            same += a == b
            py_hits += a
            rs_hits += b
            rp.append(ra)
            rr.append(rb)
        out.append({
            "video": os.path.basename(v), "frames": n, "agree": round(same / n, 4),
            "motion_frames_opencv": py_hits, "motion_frames_rust": rs_hits,
            "ratio_corr": round(float(np.corrcoef(rp, rr)[0, 1]), 4),
            "ms_per_frame_opencv": round(tp / n * 1000, 2), "ms_per_frame_rust": round(tr / n * 1000, 2),
        })
    return out


class ReplayStream:
    """StreamIngest's surface (process, read_frame) over a raw-frame replay."""

    def __init__(self, raw_path: str):
        self.process = subprocess.Popen(
            ["ffmpeg", "-v", "error", "-re", "-stream_loop", "-1", "-f", "rawvideo", "-pix_fmt", "bgr24",
             "-s", f"{W}x{H}", "-framerate", str(FPS), "-i", raw_path,
             "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"],
            stdout=subprocess.PIPE, bufsize=W * H * 3 * 2,
        )
        self.frame_size = W * H * 3

    def read_frame(self):
        raw = self.process.stdout.read(self.frame_size)
        if len(raw) != self.frame_size:
            return None
        return np.frombuffer(raw, np.uint8).reshape(H, W, 3)

    def stop(self):
        self.process.kill()
        self.process.wait()


class FullStages:
    """Everything a sample goes through on a camera with every feature on:
    YOLO, footfall line + occupancy zone, pose + ByteTrack + person-down,
    re-ID on people every 10th sample, and the live-frame WebP every 2 s.
    No network: the vision call and uploads are not part of the box's CPU."""

    def __init__(self):
        from footfall import CountingLine, FootfallCounter
        from occupancy import OccupancyCounter
        from person_down import PersonDownMonitor
        from person_tracker import PersonTracker
        from pose_detector import shared_pose
        from yolo_detector import shared_yolo

        self.yolo, self.pose = shared_yolo(), shared_pose()
        self.footfall = FootfallCounter([CountingLine("door", 0, H // 2, W, H // 2)])
        zone = {"name": "aisle", "points": [[0, 0], [W // 2, 0], [W // 2, H], [0, H]], "max_people": 50}
        self.occupancy = OccupancyCounter([zone], alerts=True)
        self.tracker = PersonTracker(0.3, 2.0, dict)
        self.down = PersonDownMonitor()
        self.n = 0
        self.last_live = 0.0

    def run(self, frame) -> None:
        import reid
        from camera_worker import CameraWorker

        now = time.time()
        self.n += 1
        dets = self.yolo.detect(frame) or []
        people = [d.bbox for d in dets if d.coco_class == "person"]
        self.footfall.update(people, now)
        self.occupancy.update(people, now)
        poses = self.pose.detect(frame) or []
        self.down.update(self.tracker.update(poses, now), now)
        if self.n % 10 == 0:
            for b in people[:8]:
                crop = frame[b.y1:b.y2, b.x1:b.x2]
                if crop.shape[0] >= 28 and crop.shape[1] >= 12:
                    reid.stripes_vector(crop)
        if now - self.last_live >= 2.0:
            self.last_live = now
            CameraWorker._encode_webp(None, frame)


async def _one(mode: str, cameras: int, seconds: float, raw: str, yolo: bool, full: bool = False) -> dict:
    import psutil

    from frame_source import make_source

    # One switch for the comparison: the Rust run uses nwframe for every
    # stage, the Python run for none.
    config.rust_stages = "auto" if mode == "rust" else "off"
    det = None
    stages = None
    if full:
        stages = [FullStages() for _ in range(cameras)]
    elif yolo:
        from yolo_detector import shared_yolo
        det = shared_yolo()
    me = psutil.Process()
    streams = [ReplayStream(raw) for _ in range(cameras)]
    sources = [make_source(s, config.idle_fps, config.active_fps, mode) for s in streams]
    assert all(s.kind == mode for s in sources), "requested loop not available"
    samples = [0] * cameras
    analysis: list[float] = []
    stop = False

    async def consume(i: int):
        while not stop:
            f = await sources[i].next_sample()
            if f is None:
                return
            samples[i] += 1
            t = time.perf_counter()
            if stages is not None:
                await asyncio.to_thread(stages[i].run, f)
            elif det is not None:
                await asyncio.to_thread(det.detect, f)
            if stages is not None or det is not None:
                analysis.append(time.perf_counter() - t)

    lags: list[float] = []

    async def ticker():
        while not stop:
            t = time.perf_counter()
            await asyncio.sleep(0.05)
            lags.append(time.perf_counter() - t - 0.05)

    peak = 0

    async def mem():
        nonlocal peak
        while not stop:
            peak = max(peak, me.memory_info().rss)
            await asyncio.sleep(0.5)

    tasks = [asyncio.create_task(consume(i)) for i in range(cameras)]
    tasks += [asyncio.create_task(ticker()), asyncio.create_task(mem())]
    await asyncio.sleep(5)  # warm-up: buffers fill, rings reach steady size
    f0 = [s.frames_processed for s in sources]
    c0 = me.cpu_times()
    s0 = list(samples)
    lags.clear()
    analysis.clear()
    t0 = time.perf_counter()
    await asyncio.sleep(seconds)
    el = time.perf_counter() - t0
    c1 = me.cpu_times()
    f1 = [s.frames_processed for s in sources]
    stop = True
    for st in streams:
        st.stop()
    for s in sources:
        s.close()
    await asyncio.wait(tasks, timeout=5)
    frames = [b - a for a, b in zip(f0, f1)]
    lags.sort()
    analysis.sort()
    return {
        "loop": mode, "cameras": cameras, "yolo": yolo, "full": full,
        "analysis_p50_ms": round(analysis[len(analysis) // 2] * 1000, 1) if analysis else None,
        "analysis_p95_ms": round(analysis[int(len(analysis) * 0.95)] * 1000, 1) if analysis else None,
        "keep_up": round(sum(frames) / (cameras * FPS * el), 3),
        "worst_camera_keep_up": round(min(frames) / (FPS * el), 3),
        "cpu_cores": round((c1.user - c0.user + c1.system - c0.system) / el, 2),
        "peak_rss_mb": round(peak / 2**20),
        "samples_per_s": round((sum(samples) - sum(s0)) / el, 1),
        "loop_lag_p99_ms": round(lags[int(len(lags) * 0.99) - 1] * 1000, 1) if lags else None,
    }


def stress(video: str, cameras: list[int], seconds: float, yolo: bool, loops: list[str], full: bool = False) -> list[dict]:
    fd, raw = tempfile.mkstemp(suffix=".bgr")
    with os.fdopen(fd, "wb") as fh:  # 8 s of real footage, replayed in a loop
        for f in decode(video, 8):
            fh.write(f.tobytes())
    results = []
    try:
        for n in cameras:
            for mode in loops:
                cmd = [sys.executable, "-m", "tools.frame_loop_bench", "_one", mode, str(n), str(seconds), raw]
                if yolo:
                    cmd.append("--yolo")
                if full:
                    cmd.append("--full")
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
                line = [ln for ln in r.stdout.splitlines() if ln.startswith("{")]
                res = json.loads(line[-1]) if line else {"loop": mode, "cameras": n, "error": r.stderr[-400:]}
                print(json.dumps(res), flush=True)
                results.append(res)
    finally:
        os.unlink(raw)
    return results


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "_one":
        mode, n, secs, raw = sys.argv[2], int(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
        print(json.dumps(asyncio.run(_one(mode, n, secs, raw, "--yolo" in sys.argv, "--full" in sys.argv))))
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("agreement")
    a.add_argument("videos", nargs="+")
    s = sub.add_parser("stress")
    s.add_argument("video")
    s.add_argument("--cameras", type=int, nargs="+", default=[1, 4, 8])
    s.add_argument("--seconds", type=float, default=30)
    s.add_argument("--yolo", action="store_true")
    s.add_argument("--full", action="store_true", help="every per-sample stage, not only YOLO")
    s.add_argument("--loops", nargs="+", default=["python", "rust"])
    args = ap.parse_args()
    if args.cmd == "agreement":
        for r in agreement(args.videos):
            print(json.dumps(r))
    else:
        stress(args.video, args.cameras, args.seconds, args.yolo, args.loops, args.full)


if __name__ == "__main__":
    main()
