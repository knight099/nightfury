import asyncio
import dataclasses
import logging
import time

import cv2
import numpy as np

from config import config
from models import CameraConfig, scale_zones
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
from task_agents import shared_agents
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
                agents_here = self.agents.wants(self.camera_config.camera_id)
                agent_tracks = []
                if config.pose_enabled and self.pose.available and (
                    self.camera_config.step_sequence or watch_down or agents_here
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
                            h, w = frame.shape[:2]
                            for event in self.agents.observe_frame(
                                self.camera_config.camera_id, w, h, yolo_detections, agent_tracks
                            ):
                                self.events_detected += 1
                                await self.packager.package_and_send(
                                    event, frame, self.ring_buffer, self.camera_config
                                )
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
        for event in self.agents.take_pending(self.camera_config.camera_id):
            self.events_detected += 1
            await self.packager.package_and_send(event, frame, self.ring_buffer, self.camera_config)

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
