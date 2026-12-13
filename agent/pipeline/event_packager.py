import asyncio
import logging
import tempfile
import uuid
from datetime import datetime, timezone

import cv2
import numpy as np

from config import config
from gcs_uploader import GCSUploader
from api_client import EVENT_SCHEMA_VERSION, ApiClient
from event_outbox import EventOutbox, OutboxSender, get_outbox
from models import CameraConfig, DetectedEvent
from nwaccel import rust
from reid import get_describer
from ring_buffer import RingBuffer

logger = logging.getLogger(__name__)


class EventPackager:
    """Packages detected events: annotate snapshot, cut clip, upload, post to API."""

    def __init__(self, gcs: GCSUploader, api: ApiClient, outbox: EventOutbox | None = None):
        self.gcs = gcs
        self.api = api
        self.outbox = outbox or get_outbox()
        self.sender = OutboxSender(self.outbox, api, gcs)

    async def package_and_send(
        self,
        event: DetectedEvent,
        frame: np.ndarray,
        ring_buffer: RingBuffer,
        camera_config: CameraConfig,
        clip_override: bytes | None = None,
    ) -> str | None:
        """Persist the event to the outbox, then try to deliver it now.

        Returns the event_id once the event is safely on disk, whether or not
        the backend has it yet — an undelivered event is retried by the
        supervisor's drain loop, never lost to a failed upload or POST.
        Returns None only if the event could not even be written locally.
        """
        event_id = str(uuid.uuid4())
        timestamp = datetime.now(timezone.utc)
        date_path = timestamp.strftime("%Y/%m/%d")
        base_path = f"{camera_config.org_id}/{date_path}/{camera_config.camera_id}/{event_id}"

        snapshot, ok = await asyncio.to_thread(self._snapshot, frame, event)
        # A task agent's longer window comes cut from the segment recorder.
        clip_bytes = clip_override if clip_override is not None else await self._cut_clip(ring_buffer)

        payload = {
            "camera_id": camera_config.camera_id,
            "client_event_id": event_id,
            "schema_version": EVENT_SCHEMA_VERSION,
            "timestamp": timestamp.isoformat(),
            "event_type": event.event_type,
            "confidence": event.confidence,
            "severity": event.severity,
            "description": event.description,
            "bounding_boxes": [
                {"x1": bb.x1, "y1": bb.y1, "x2": bb.x2, "y2": bb.y2, "label": bb.label}
                for bb in event.bounding_boxes
            ],
            "snapshot_url": None,
            "clip_url": None,
            "ai_model": event.ai_model or config.gemini_model,
        }
        if event.metadata:
            payload["metadata_extra"] = event.metadata
        if camera_config.reid:
            # From the clean frame (the snapshot drew on a copy).
            appearance = get_describer().describe(frame, event.bounding_boxes)
            if appearance:
                payload["appearance"] = appearance
        try:
            await self.outbox.put(
                event_id, camera_config.camera_id, base_path, payload,
                snapshot if ok else None, clip_bytes,
            )
        except Exception as e:
            logger.error(f"[{camera_config.name}] could not persist event locally: {e}")
            return None

        result = await self.sender.deliver(event_id)
        if result == "sent":
            logger.info(
                f"[{camera_config.name}] Event posted: {event.event_type} "
                f"({event.confidence:.0%}) — {event.description}"
            )
        elif result == "retry":
            logger.info(f"[{camera_config.name}] Event {event_id} queued in outbox for retry")
        return event_id

    def _snapshot(self, frame: np.ndarray, event: DetectedEvent) -> tuple[bytes | None, bool]:
        """The frame with the event's boxes drawn, as WebP q85."""
        nw = rust()
        if nw is not None:
            boxes = [(int(b.x1), int(b.y1), int(b.x2), int(b.y2), f"{b.label} {event.confidence:.0%}")
                     for b in event.bounding_boxes]
            return nw.annotate_webp(frame, boxes, 85.0), True
        ok, buf = cv2.imencode(".webp", self._annotate_frame(frame, event), [cv2.IMWRITE_WEBP_QUALITY, 85])
        return (buf.tobytes() if ok else None), ok

    def _annotate_frame(self, frame: np.ndarray, event: DetectedEvent) -> np.ndarray:
        """Draw bounding boxes and labels on frame."""
        annotated = frame.copy()
        color = (30, 144, 255)  # electric blue BGR

        for bbox in event.bounding_boxes:
            cv2.rectangle(annotated, (bbox.x1, bbox.y1), (bbox.x2, bbox.y2), color, 2)
            label = f"{bbox.label} {event.confidence:.0%}"
            label_size = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)[0]
            cv2.rectangle(
                annotated,
                (bbox.x1, bbox.y1 - label_size[1] - 8),
                (bbox.x1 + label_size[0] + 4, bbox.y1),
                color,
                -1,
            )
            cv2.putText(
                annotated, label,
                (bbox.x1 + 2, bbox.y1 - 4),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1,
            )

        return annotated

    async def _cut_clip(self, ring_buffer: RingBuffer) -> bytes | None:
        """Extract ~10s clip from ring buffer, encode as H.264 MP4."""
        if hasattr(ring_buffer, "get_clip_input"):
            # nwframe keeps clip frames as YUV 4:2:0 or JPEG; it says which.
            args, data, count = ring_buffer.get_clip_input(seconds_before=5)
            if count < 20:
                return None
            return await self._encode_clip(args, data)
        frames = ring_buffer.get_window(seconds_before=5)
        if len(frames) < 20:
            return None
        return await self._encode_clip(
            ["-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{config.frame_width}x{config.frame_height}", "-r", "10"],
            b"".join(f.tobytes() for f in frames),
        )

    async def _encode_clip(self, input_args: list[str], data: bytes) -> bytes | None:

        try:
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=True) as tmp:
                process = await asyncio.create_subprocess_exec(
                    config.ffmpeg_path,
                    "-y", *input_args,
                    "-i", "pipe:0",
                    "-c:v", "libx264",
                    "-crf", "28",
                    "-preset", "fast",
                    "-movflags", "+faststart",
                    "-an",
                    tmp.name,
                    stdin=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await process.communicate(input=data)

                if process.returncode != 0:
                    logger.warning(f"FFmpeg clip encoding failed: {stderr.decode()[:200]}")
                    return None

                with open(tmp.name, "rb") as f:
                    return f.read()
        except Exception as e:
            logger.warning(f"Clip cutting failed: {e}")
            return None
