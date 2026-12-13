import asyncio
import dataclasses
import logging
import os
import time

import cv2
import numpy as np

from config import config
from models import BoundingBox, CameraConfig, scale_zones
from stream_ingest import StreamIngest
from frame_source import make_source
from footfall import FootfallCounter, lines_from_config
from occupancy import OccupancyCounter
from person_down import PersonDownMonitor
from vision_router import VisionRouter
from event_packager import EventPackager
from gcs_uploader import GCSUploader
from api_client import ApiClient
from yolo_detector import decide, shared_yolo
from task_agents import ObjectTracker, shared_agents, to_event
from edge_skills import shared_skills
from escalation_broker import shared_broker
import segment_recorder
from pose_detector import shared_pose
from person_tracker import PersonTracker
from sequence_engine import SequenceState, advance, build_detected_event
from yolo_detector import point_in_polygon
from nwaccel import rust

logger = logging.getLogger(__name__)


class CameraWorker:
    """
    Main processing pipeline for a single camera.
    Runs in its own asyncio task: ingest → buffer → motion → sample → AI → package.
    """

    def __init__(self, camera_config: CameraConfig, gemini: VisionRouter):
        self.camera_config = camera_config
        self.stream = StreamIngest(camera_config)
        # The per-frame part (read, clip buffer, motion, sampling): Rust
        # nwframe when installed, else the Python loop. See frame_source.py.
        self.source = make_source(self.stream, camera_config.idle_fps, camera_config.active_fps)
        self.ring_buffer = self.source.ring_buffer
        self.gemini = gemini
        self.yolo = shared_yolo()
        self.agents = shared_agents()
        self.skills = shared_skills()
        self.broker = shared_broker()
        self.objects = None  # ObjectTracker, made when an agent needs tracks
        self.recorder: segment_recorder.Recorder | None = None
        self._demand_at = 0.0
        self._rates: tuple[float, float] | None = None
        self.agent_events = 0
        self.agent_verify_rejected = 0
        # Footfall runs off the YOLO person detections the gate already
        # produces — no extra inference, so a camera with counting lines costs
        # no more per frame than one without.
        self.footfall = FootfallCounter(lines_from_config(camera_config.counting_lines))
        self.occupancy = OccupancyCounter.for_camera(camera_config)
        self.person_down = PersonDownMonitor()
        self.pose = shared_pose()
        self.tracker = PersonTracker(
            iou_threshold=config.track_iou_threshold,
            ttl_seconds=config.track_ttl_seconds,
            sequence_state_factory=SequenceState,
        )
        self.api = ApiClient()
        self.gcs = GCSUploader(self.api)
        self.packager = EventPackager(self.gcs, self.api)

        self._running = False
        self._task: asyncio.Task | None = None
        self._latest_frame_task: asyncio.Task | None = None
        self._last_uploaded_frame_id: int | None = None
        self._px_key: tuple | None = None
        self._px_config: CameraConfig = camera_config

        # Stats
        self.events_detected = 0
        self.gemini_calls = 0
        self.gemini_skipped = 0
        self._gemini_last_call = 0.0
        self._gemini_day = ""
        self._gemini_today = 0
        self.yolo_calls = 0
        self.yolo_gated_frames = 0
        self.yolo_fastpath_events = 0
        self.pose_calls = 0
        self.sequence_events = 0
        self.last_frame_time: float = 0
        self.errors: list[str] = []

        # Analysis-time accounting. Feeds the agent's measured capacity: the
        # fraction of wall-clock time this camera spends actually analysing is
        # what tells us whether the box can take more cameras. Reset each time
        # it is read, so each health round reports its own window rather than a
        # lifetime average that stops responding to change.
        self._analysis_seconds: float = 0.0
        self._utilisation_window_start: float = time.time()

    async def start(self):
        """Start the camera processing pipeline."""
        self._running = True
        await self.stream.start()
        self._task = asyncio.create_task(self._run_loop())
        self._latest_frame_task = asyncio.create_task(self._latest_frame_loop())
        logger.info(f"[{self.camera_config.name}] Worker started")

    async def stop(self):
        """Stop the camera processing pipeline."""
        self._running = False
        tasks = [t for t in (self._task, self._latest_frame_task) if t is not None]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.source.close()
        await self.stream.stop()
        await self.api.close()
        logger.info(f"[{self.camera_config.name}] Worker stopped")

    async def _run_loop(self):
        """Main frame processing loop."""
        while self._running:
            try:
                # Every decoded frame is read, buffered, motion-checked and
                # offered to the sampler inside the source; only kept frames
                # come back here.
                frame = await self.source.next_sample()

                if frame is None:
                    self.source.restart()
                    if not await self.stream.reconnect():
                        self._running = False
                        self.errors.append("stream_lost")
                        break
                    continue

                self.last_frame_time = time.time()
                await self._drain_agent_ticks(frame)

                # Everything past this point is the expensive part (pose, YOLO,
                # Gemini escalation) — the part whose cost decides how many
                # cameras fit on this box.
                analysis_started = time.time()
                cfg = self._pixel_config(frame)

                watch_down = "person_down" in self.camera_config.enabled_events
                demand = self.agents.demand(self.camera_config.camera_id)
                agents_here = bool(demand["skills"])
                agent_tracks = []
                if config.pose_enabled and self.pose.available and (
                    self.camera_config.step_sequence or watch_down or "pose" in demand["skills"]
                ):
                    self.pose_calls += 1
                    poses = await asyncio.to_thread(self.pose.detect, frame)
                    if poses is not None:
                        tracks = self.tracker.update(poses, time.time())
                        if agents_here:
                            agent_tracks = tracks
                        if watch_down:
                            for event in self.person_down.update(
                                tracks, time.time(), config.pose_keypoint_confidence
                            ):
                                self.events_detected += 1
                                await self.packager.package_and_send(
                                    event, frame, self.ring_buffer, self.camera_config
                                )
                        for track in (tracks if self.camera_config.step_sequence else []):
                            zone_name = self._zone_for_bbox(track.pose.bbox, cfg)
                            seq_event = advance(
                                track.sequence_state, self.camera_config.step_sequence,
                                zone_name, track.pose.label, time.time(),
                            )
                            if seq_event is not None:
                                self.sequence_events += 1
                                event = build_detected_event(seq_event, track.pose.bbox)
                                self.events_detected += 1
                                await self.packager.package_and_send(
                                    event, frame, self.ring_buffer, self.camera_config
                                )

                if config.yolo_enabled and self.yolo.available:
                    self.yolo_calls += 1
                    yolo_detections = await asyncio.to_thread(self.yolo.detect, frame)

                    if yolo_detections is None:
                        # Inference errored mid-run; fail toward the safe path
                        # (escalate to Gemini) rather than silently dropping
                        # the frame. Do NOT call decide() with None.
                        logger.warning(
                            f"[{self.camera_config.name}] YOLO inference error on this "
                            "frame; escalating to Gemini instead of dropping"
                        )
                    else:
                        if agents_here:
                            await self._observe_agents(demand, frame, yolo_detections, agent_tracks)
                        # Count crossings BEFORE decide() branches: the "drop"
                        # path returns early, and footfall must still be
                        # counted on a frame that produced no event.
                        people = [d.bbox for d in yolo_detections if d.coco_class == "person"]
                        if self.footfall.lines:
                            self.footfall.update(people, time.time())
                        if self.occupancy is not None:
                            for event in self.occupancy.update(people, time.time(), cfg.detection_zones):
                                self.events_detected += 1
                                await self.packager.package_and_send(
                                    event, frame, self.ring_buffer, self.camera_config
                                )

                        decision = decide(
                            yolo_detections, cfg,
                            config.yolo_fastpath_confidence, config.yolo_escalate_floor,
                        )

                        if decision.action == "drop":
                            self.yolo_gated_frames += 1
                            self._record_analysis(analysis_started)
                            continue

                        if decision.action == "emit":
                            self.yolo_fastpath_events += len(decision.events)
                            for event in decision.events:
                                self.events_detected += 1
                                await self.packager.package_and_send(
                                    event, frame, self.ring_buffer, self.camera_config
                                )
                            self._record_analysis(analysis_started)
                            continue

                        # decision.action == "escalate" -> fall through to Gemini below

                # Cost guard: YOLO escalated (or is unavailable), but Gemini is
                # only consulted within the per-camera interval and daily cap.
                if not self._gemini_budget_ok(time.time()):
                    self.gemini_skipped += 1
                    self._record_analysis(analysis_started)
                    continue

                # Encode frame as JPEG for Gemini
                frame_jpeg = await asyncio.to_thread(self._encode_jpeg, frame)

                # Send to Gemini Vision
                self.gemini_calls += 1
                events = await self.gemini.analyze_frame(frame_jpeg, self.camera_config)

                # Package and send each detected event
                for event in events:
                    self.events_detected += 1
                    await self.packager.package_and_send(
                        event, frame, self.ring_buffer, self.camera_config
                    )

                self._record_analysis(analysis_started)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[{self.camera_config.name}] Pipeline error: {e}")
                self.errors.append(str(e)[:100])
                await asyncio.sleep(1)

    async def _drain_agent_ticks(self, frame) -> None:
        """Task-agent emissions the supervisor's tick queued for this camera."""
        self._apply_demand()
        for item in self.agents.take_pending(self.camera_config.camera_id):
            await self._emit_agent(item, frame, [])

    async def _observe_agents(self, demand: dict, frame, yolo_detections, pose_tracks) -> None:
        """Only the skills the agents here need, then one observation (same
        steps as nwpipe's observe_agents)."""
        h, w = frame.shape[:2]
        cid = self.camera_config.camera_id
        dets = [(d.coco_class, float(d.confidence), (float(d.bbox.x1), float(d.bbox.y1), float(d.bbox.x2), float(d.bbox.y2)))
                for d in yolo_detections]
        skills = set(demand["skills"])
        ov = self.skills.open_vocab
        if ov is not None and "open_vocab" in skills:
            wanted = [c for c in demand["open_classes"] if ov.knows(c)]
            if wanted:
                try:
                    found = await asyncio.to_thread(ov.detect, frame, wanted)
                    dets += [(c, float(p), tuple(float(v) for v in b)) for c, p, b in found]
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[{self.camera_config.name}] open-vocabulary detector failed: {e}")
        objects = []
        if "track" in skills:
            if self.objects is None:
                self.objects = ObjectTracker()
            objects = self.objects.update([d[2] for d in dets])
        texts: list = []
        if self.skills.plates is not None and "plate_ocr" in skills:
            idx = [i for i, d in enumerate(dets) if d[0] in ("car", "truck", "bus", "motorcycle")]
            if idx:
                reads = await asyncio.to_thread(self.skills.plates.read, frame, [dets[i][2] for i in idx])
                texts = [None] * len(dets)
                for i, r in zip(idx, reads):
                    texts[i] = r[0] if r else None
        scene = {}
        if self.skills.scene is not None and "scene_embed" in skills and demand["prompts"]:
            try:
                scene = await asyncio.to_thread(self.skills.scene.score, frame, list(demand["prompts"]))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{self.camera_config.name}] scene embedder failed: {e}")
        tracks = [(int(t.track_id), (t.pose.bbox.x1, t.pose.bbox.y1, t.pose.bbox.x2, t.pose.bbox.y2), str(t.pose.label))
                  for t in pose_tracks]
        events, seen = self.agents.observe_full(cid, w, h, dets, tracks, objects, texts, scene)
        for item in events:
            await self._emit_agent(item, frame, seen)

    async def _emit_agent(self, item: dict, frame, seen: list[dict]) -> None:
        """Boxes of the named tracks, the broker's verdict when asked ("no"
        drops it), a recorder clip when the rule's window is longer than the ring."""
        e = item["emission"]
        tracks = set(e.get("track_ids") or [])
        boxes = [
            BoundingBox(x1=int(d["bbox"][0]), y1=int(d["bbox"][1]), x2=int(d["bbox"][2]), y2=int(d["bbox"][3]), label=d["class"])
            for d in seen if d.get("track_id") in tracks
        ]
        event = to_event(item, boxes)
        if e.get("verify"):
            v = await self.broker.verify(self.gemini, self.camera_config.camera_id, item["agent_id"], e, e["verify"], frame,
                                         [(b.x1, b.y1, b.x2, b.y2) for b in boxes])
            event.metadata["verification"] = v.to_json()
            if v.rejects:
                self.agent_verify_rejected += 1
                logger.info(f"[{self.camera_config.name}] task agent {e['agent']} rule {e['rule_id']}: cloud check said no ({v.reason}); dropped")
                return
        self.agent_events += 1
        self.events_detected += 1
        rec = self.recorder if self.recorder is not None and self.recorder.running else None
        if rec is not None and e["pre_ms"] + e["post_ms"] > 6000:
            asyncio.create_task(self._send_with_recording(rec, event, frame, e))
            return
        await self.packager.package_and_send(event, frame, self.ring_buffer, self.camera_config)

    async def _send_with_recording(self, rec, event, frame, e: dict) -> None:
        ts = e["ts_ms"] / 1000.0
        ready = ts + e["post_ms"] / 1000.0 + rec.segment_seconds + 1.0
        await asyncio.sleep(max(0.0, min(600.0, ready - time.time())))
        clip = await rec.cut(ts - e["pre_ms"] / 1000.0, ts + e["post_ms"] / 1000.0)
        await self.packager.package_and_send(event, frame, self.ring_buffer, self.camera_config, clip_override=clip)

    def _apply_demand(self) -> None:
        """Demand scheduler + recorder, at most every 5 s."""
        now = time.time()
        if now - self._demand_at < 5.0:
            return
        self._demand_at = now
        cam = self.camera_config
        d = self.agents.demand(cam.camera_id)
        idle = max(cam.idle_fps or config.idle_fps, min(d["min_fps"], 30.0))
        rates = (idle, max(cam.active_fps or config.active_fps, idle))
        if rates != self._rates:
            self._rates = rates
            setter = getattr(self.source, "set_rates", None)
            if setter is not None:
                setter(*rates)
        mode = segment_recorder.mode()
        want = (mode == "on" or (mode == "demand" and d["record_s"] > 6.0)) and bool(cam.rtsp_url)
        if want and self.recorder is None:
            self.recorder = segment_recorder.Recorder(
                config.nightwatch_state_dir, cam.camera_id, config.ffmpeg_path, int(float(os.environ.get("SEGMENT_SECONDS", 10))),
                max(float(os.environ.get("SEGMENT_KEEP_MINUTES", 10)), d["record_s"] / 30.0),
                int(float(os.environ.get("SEGMENT_MAX_MB", 512))))
            logger.info(f"[{cam.name}] segment recorder on (kept on this box only)")
        elif not want and self.recorder is not None:
            self.recorder.clear()
            self.recorder = None
            logger.info(f"[{cam.name}] segment recorder off; recording deleted")
        if self.recorder is not None:
            self.recorder.ensure(cam.rtsp_url)
            self.recorder.prune(now)

    async def _latest_frame_loop(self):
        """Periodically encode and upload the most recent frame to GCS for live snapshot polling."""
        while self._running:
            try:
                await asyncio.sleep(config.latest_frame_interval_seconds)
                got = self._current_frame()
                if got is None:
                    continue
                frame_id, frame = got
                # Skip if the frame hasn't changed since the last upload.
                if frame_id == self._last_uploaded_frame_id:
                    continue

                webp_bytes = await asyncio.to_thread(self._encode_webp, frame)
                if webp_bytes is None:
                    continue

                path = f"latest/{self.camera_config.camera_id}.webp"
                try:
                    await self.gcs.upload(path, webp_bytes, "image/webp")
                    self._last_uploaded_frame_id = frame_id
                except Exception as e:
                    logger.warning(
                        f"[{self.camera_config.name}] latest-frame upload failed: {e}"
                    )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(
                    f"[{self.camera_config.name}] latest-frame loop error: {e}"
                )

    def _gemini_budget_ok(self, now: float) -> bool:
        """Allow a Gemini call only within the interval and daily cap; records it if allowed."""
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if day != self._gemini_day:
            self._gemini_day, self._gemini_today = day, 0
        if self._gemini_today >= config.gemini_daily_cap_per_camera:
            return False
        if now - self._gemini_last_call < config.gemini_min_interval_seconds:
            return False
        self._gemini_last_call = now
        self._gemini_today += 1
        return True

    def _pixel_config(self, frame) -> CameraConfig:
        """camera_config with zones in this frame's pixels (cached)."""
        h, w = frame.shape[:2]
        key = (id(self.camera_config), w, h)
        if key != self._px_key:
            self._px_key = key
            self._px_config = dataclasses.replace(
                self.camera_config,
                detection_zones=scale_zones(self.camera_config.detection_zones, w, h),
            )
        return self._px_config

    def _zone_for_bbox(self, bbox, cfg=None):
        cx = (bbox.x1 + bbox.x2) / 2
        cy = (bbox.y1 + bbox.y2) / 2
        for zone in (cfg or self.camera_config).detection_zones:
            if point_in_polygon(cx, cy, zone.get("points", [])):
                return zone.get("name")
        return None

    @staticmethod
    def _encode_jpeg(frame: np.ndarray) -> bytes:
        nw = rust()
        if nw is not None:
            return nw.encode_jpeg(frame, 80)
        return cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()

    def _encode_webp(self, frame: np.ndarray) -> bytes | None:
        nw = rust()
        if nw is not None:
            return nw.encode_webp(frame, float(config.latest_frame_quality))
        ok, buf = cv2.imencode(
            ".webp", frame, [cv2.IMWRITE_WEBP_QUALITY, config.latest_frame_quality]
        )
        if not ok:
            return None
        return buf.tobytes()

    def heartbeat_payload(self) -> dict:
        """This camera's slice of the agent's batched heartbeat.

        Returns the payload rather than posting it: the supervisor sends one
        request per agent covering every camera. Posting per camera cost one
        HTTP request and one row update per camera per round — at 400 cameras
        that is ~13 requests/sec and ~13 writes/sec, permanently, just for
        health reporting.
        """
        return {
            "camera_id": self.camera_config.camera_id,
            "status": "online" if self._running and self.stream.is_running else "error",
            "frames_processed": self.frames_processed,
            "events_detected": self.events_detected,
            "gemini_calls": self.gemini_calls,
            "gemini_skipped": self.gemini_skipped,
            "using_substream": self.stream.using_substream,
            "decoder": self.stream.decoder,
            "yolo_calls": self.yolo_calls,
            "yolo_gated_frames": self.yolo_gated_frames,
            "yolo_fastpath_events": self.yolo_fastpath_events,
            "agent_events": self.agent_events,
            "agent_verify_rejected": self.agent_verify_rejected,
            "recording": bool(self.recorder is not None and self.recorder.running),
            "pose_calls": self.pose_calls,
            "sequence_events": self.sequence_events,
            "buffer_duration": self.ring_buffer.duration_seconds,
            "sampler_state": self.source.sampler_state,
            "frame_loop": self.source.kind,
            "errors": self.errors[-5:],
            # Drained here, so counts are reported exactly once and the
            # heartbeat interval defines the bucket. A dropped heartbeat loses
            # that bucket rather than double-counting the next one.
            "footfall": self.footfall.drain() if self.footfall.lines else {},
            "occupancy": self.occupancy.drain() if self.occupancy is not None else {},
            # Provider-reported vision token usage since the last heartbeat.
            "ai_usage": self.gemini.drain_usage(self.camera_config.camera_id)
            if hasattr(self.gemini, "drain_usage") else [],
        }

    def _record_analysis(self, started: float) -> None:
        self._analysis_seconds += time.time() - started

    def consume_utilisation(self) -> float:
        """Fraction of wall time spent analysing since the last call.

        Reading resets the window, so consecutive health rounds each report
        their own interval. Values above 1.0 are possible and meaningful — the
        pipeline offloads inference to threads, so a saturated box can spend
        more analysis-seconds than wall-seconds.
        """
        now = time.time()
        elapsed = now - self._utilisation_window_start
        analysis = self._analysis_seconds
        self._analysis_seconds = 0.0
        self._utilisation_window_start = now
        if elapsed <= 0:
            return 0.0
        return analysis / elapsed

    @property
    def frames_processed(self) -> int:
        return self.source.frames_processed

    def _current_frame(self) -> tuple[object, np.ndarray] | None:
        """(identity, frame) of the newest frame; identity changes per frame."""
        source = getattr(self, "source", None)
        if source is None:  # built without __init__ (tests)
            f = getattr(self, "_last_frame", None)
            return None if f is None else (id(f), f)
        return source.latest()

    @property
    def last_frame(self) -> np.ndarray | None:
        got = self._current_frame()
        return None if got is None else got[1]

    def set_load_factor(self, factor: float) -> None:
        self.source.set_load_factor(factor)

    @property
    def is_alive(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def stream_config_signature(self) -> tuple:
        c = self.camera_config
        return (c.ingest_mode, c.rtsp_url, c.stream_key, c.idle_fps, c.active_fps)

    def update_config(self, new_config: CameraConfig) -> None:
        """Update non-stream-affecting config fields in place.

        Stream-affecting fields (ingest_mode, rtsp_url, stream_key, idle_fps,
        active_fps) are NOT applied here; the supervisor must restart the
        worker if those changed.
        """
        if (new_config.step_sequence != self.camera_config.step_sequence
                or new_config.detection_zones != self.camera_config.detection_zones):
            self.tracker.reset_sequences()
        if (new_config.detection_zones != self.camera_config.detection_zones
                or set(new_config.enabled_events) != set(self.camera_config.enabled_events)):
            self.occupancy = OccupancyCounter.for_camera(new_config)
        self.camera_config = new_config
        logger.info(
            f"[{new_config.name}] config updated "
            f"(sensitivity={new_config.sensitivity}, "
            f"events={new_config.enabled_events}, "
            f"zones={len(new_config.detection_zones)})"
        )
