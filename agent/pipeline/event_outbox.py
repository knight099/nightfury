"""Persist-first event outbox.

An event is written to local disk (SQLite row + snapshot/clip files) before
anything touches the network. Delivery then runs in stages, each result
stored before the next starts:

    1. upload the snapshot (signed URL from the backend), store its gs:// URI
    2. upload the clip, if there is one, store its URI
    3. POST /internal/events with client_event_id = the outbox key

A crash, power cut or backend outage at any point leaves the event on disk and
it resumes from the stage it reached. The backend dedupes on
(org_id, client_event_id), so a POST that landed but whose 201 was lost is
answered as a duplicate rather than stored twice.

The outbox is bounded: past ``max_bytes`` the clips of the oldest events are
dropped first (the event and snapshot still go), then whole oldest events.
Every drop is counted and reported in the heartbeat as ``event_backlog``.
"""
import asyncio
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    event_id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    gcs_base TEXT NOT NULL,
    payload TEXT NOT NULL,
    has_snapshot INTEGER NOT NULL DEFAULT 0,
    has_clip INTEGER NOT NULL DEFAULT 0,
    snapshot_url TEXT,
    clip_url TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_created ON outbox(created_at);
CREATE TABLE IF NOT EXISTS outbox_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

BACKOFF_BASE_SECONDS = 5.0
BACKOFF_MAX_SECONDS = 600.0


@dataclass
class OutboxEntry:
    event_id: str
    camera_id: str
    gcs_base: str
    payload: dict
    has_snapshot: bool
    has_clip: bool
    snapshot_url: str | None
    clip_url: str | None
    attempts: int


class EventOutbox:
    def __init__(self, directory: str, max_rows: int = 10000, max_bytes: int = 2 * 1024**3):
        self.directory = directory
        self.media_dir = os.path.join(directory, "media")
        os.makedirs(self.media_dir, exist_ok=True)
        self.max_rows = max_rows
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            os.path.join(directory, "outbox.sqlite3"),
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
        except sqlite3.DatabaseError as e:
            logger.warning(f"outbox pragmas failed: {e}")
        self._conn.executescript(_SCHEMA)
        # Event ids being delivered right now, so the immediate attempt and
        # the background drainer never work the same event at once.
        self.in_flight: set[str] = set()

    # ---- paths ----

    def _event_dir(self, event_id: str) -> str:
        return os.path.join(self.media_dir, event_id)

    def snapshot_path(self, event_id: str) -> str:
        return os.path.join(self._event_dir(event_id), "snapshot.webp")

    def clip_path(self, event_id: str) -> str:
        return os.path.join(self._event_dir(event_id), "clip.mp4")

    # ---- sync internals ----

    @staticmethod
    def _write_durable(path: str, data: bytes) -> None:
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    def _put_sync(self, event_id, camera_id, gcs_base, payload, snapshot, clip) -> None:
        os.makedirs(self._event_dir(event_id), exist_ok=True)
        size = 0
        if snapshot:
            self._write_durable(self.snapshot_path(event_id), snapshot)
            size += len(snapshot)
        if clip:
            self._write_durable(self.clip_path(event_id), clip)
            size += len(clip)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO outbox (event_id, camera_id, gcs_base, payload,"
                " has_snapshot, has_clip, bytes, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (event_id, camera_id, gcs_base, json.dumps(payload, default=str),
                 int(bool(snapshot)), int(bool(clip)), size, time.time()),
            )
            self._enforce_bounds_locked()

    def _bump_dropped_locked(self, n: int) -> None:
        self._conn.execute(
            "INSERT INTO outbox_meta (key, value) VALUES ('dropped', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
            (n,),
        )

    def _enforce_bounds_locked(self) -> None:
        count, total = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM outbox"
        ).fetchone()
        # 1. Shed clips of the oldest events not yet uploaded.
        if total > self.max_bytes:
            rows = self._conn.execute(
                "SELECT event_id FROM outbox WHERE has_clip = 1 AND clip_url IS NULL"
                " ORDER BY created_at ASC"
            ).fetchall()
            for (event_id,) in rows:
                if total <= self.max_bytes:
                    break
                if event_id in self.in_flight:
                    continue
                freed = self._file_size(self.clip_path(event_id))
                self._unlink(self.clip_path(event_id))
                self._conn.execute(
                    "UPDATE outbox SET has_clip = 0, bytes = MAX(bytes - ?, 0) WHERE event_id = ?",
                    (freed, event_id),
                )
                total -= freed
                logger.warning(f"outbox over {self.max_bytes} bytes: dropped clip of {event_id}")
        # 2. Then whole oldest events.
        if total > self.max_bytes or count > self.max_rows:
            rows = self._conn.execute(
                "SELECT event_id, bytes FROM outbox ORDER BY created_at ASC"
            ).fetchall()
            dropped = 0
            for event_id, size in rows:
                if total <= self.max_bytes and count <= self.max_rows:
                    break
                if event_id in self.in_flight:
                    continue
                self._conn.execute("DELETE FROM outbox WHERE event_id = ?", (event_id,))
                shutil.rmtree(self._event_dir(event_id), ignore_errors=True)
                total -= size
                count -= 1
                dropped += 1
            if dropped:
                self._bump_dropped_locked(dropped)
                logger.warning(f"outbox full: dropped {dropped} oldest event(s)")

    @staticmethod
    def _file_size(path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    @staticmethod
    def _unlink(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass

    def _due_sync(self, limit: int) -> list[OutboxEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT event_id, camera_id, gcs_base, payload, has_snapshot, has_clip,"
                " snapshot_url, clip_url, attempts FROM outbox"
                " WHERE next_attempt_at <= ? ORDER BY created_at ASC LIMIT ?",
                (time.time(), limit),
            ).fetchall()
        return [self._entry(r) for r in rows]

    def _get_sync(self, event_id: str) -> OutboxEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT event_id, camera_id, gcs_base, payload, has_snapshot, has_clip,"
                " snapshot_url, clip_url, attempts FROM outbox WHERE event_id = ?",
                (event_id,),
            ).fetchone()
        return self._entry(row) if row else None

    @staticmethod
    def _entry(r) -> OutboxEntry:
        return OutboxEntry(
            event_id=r[0], camera_id=r[1], gcs_base=r[2], payload=json.loads(r[3]),
            has_snapshot=bool(r[4]), has_clip=bool(r[5]),
            snapshot_url=r[6], clip_url=r[7], attempts=r[8],
        )

    def _set_url_sync(self, event_id: str, kind: str, url: str) -> None:
        col = {"snapshot": "snapshot_url", "clip": "clip_url"}[kind]
        path = self.snapshot_path(event_id) if kind == "snapshot" else self.clip_path(event_id)
        freed = self._file_size(path)
        with self._lock:
            self._conn.execute(
                f"UPDATE outbox SET {col} = ?, bytes = MAX(bytes - ?, 0) WHERE event_id = ?",
                (url, freed, event_id),
            )
        # The object is in GCS now; the local copy is no longer needed.
        self._unlink(path)

    def _retry_sync(self, event_id: str, error: str) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts FROM outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
            if not row:
                return
            attempts = row[0] + 1
            delay = min(BACKOFF_BASE_SECONDS * (2 ** (attempts - 1)), BACKOFF_MAX_SECONDS)
            self._conn.execute(
                "UPDATE outbox SET attempts = ?, next_attempt_at = ?, last_error = ?"
                " WHERE event_id = ?",
                (attempts, time.time() + delay, error[:500], event_id),
            )

    def _remove_sync(self, event_id: str, dropped: bool) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM outbox WHERE event_id = ?", (event_id,))
            if dropped:
                self._bump_dropped_locked(1)
        shutil.rmtree(self._event_dir(event_id), ignore_errors=True)

    def _stats_sync(self) -> dict:
        with self._lock:
            count, total, oldest = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0), MIN(created_at) FROM outbox"
            ).fetchone()
            row = self._conn.execute(
                "SELECT value FROM outbox_meta WHERE key = 'dropped'"
            ).fetchone()
        return {
            "pending": int(count),
            "oldest_seconds": int(time.time() - oldest) if oldest else None,
            "bytes": int(total),
            "dropped": int(row[0]) if row else 0,
        }

    def _import_legacy_sync(self, legacy_path: str) -> int:
        """Move rows from the old payload-only queue (URLs already set) in."""
        if not os.path.exists(legacy_path):
            return 0
        try:
            legacy = sqlite3.connect(legacy_path)
            rows = legacy.execute("SELECT id, payload FROM events ORDER BY id").fetchall()
            legacy.close()
        except sqlite3.DatabaseError as e:
            logger.warning(f"legacy queue unreadable, skipping import: {e}")
            return 0
        import uuid

        imported = 0
        for _, payload_json in rows:
            try:
                payload = json.loads(payload_json)
            except json.JSONDecodeError:
                continue
            event_id = payload.get("client_event_id") or str(uuid.uuid4())
            payload["client_event_id"] = event_id
            with self._lock:
                self._conn.execute(
                    "INSERT OR IGNORE INTO outbox (event_id, camera_id, gcs_base, payload,"
                    " snapshot_url, clip_url, created_at) VALUES (?,?,?,?,?,?,?)",
                    (event_id, payload.get("camera_id", ""), "", json.dumps(payload),
                     payload.get("snapshot_url"), payload.get("clip_url"), time.time()),
                )
            imported += 1
        for suffix in ("", "-wal", "-shm"):
            self._unlink(legacy_path + suffix)
        if imported:
            logger.info(f"imported {imported} event(s) from legacy offline queue")
        return imported

    # ---- async API ----

    async def put(self, event_id: str, camera_id: str, gcs_base: str, payload: dict,
                  snapshot: bytes | None, clip: bytes | None) -> None:
        await asyncio.to_thread(self._put_sync, event_id, camera_id, gcs_base, payload, snapshot, clip)

    async def due(self, limit: int = 20) -> list[OutboxEntry]:
        return await asyncio.to_thread(self._due_sync, limit)

    async def get(self, event_id: str) -> OutboxEntry | None:
        return await asyncio.to_thread(self._get_sync, event_id)

    async def set_url(self, event_id: str, kind: str, url: str) -> None:
        await asyncio.to_thread(self._set_url_sync, event_id, kind, url)

    async def retry_later(self, event_id: str, error: str) -> None:
        await asyncio.to_thread(self._retry_sync, event_id, error)

    async def remove(self, event_id: str, dropped: bool = False) -> None:
        await asyncio.to_thread(self._remove_sync, event_id, dropped)

    async def stats(self) -> dict:
        return await asyncio.to_thread(self._stats_sync)

    async def import_legacy(self, legacy_path: str) -> int:
        return await asyncio.to_thread(self._import_legacy_sync, legacy_path)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class OutboxSender:
    """Moves outbox entries through upload → upload → post."""

    def __init__(self, outbox: EventOutbox, api, gcs):
        self.outbox = outbox
        self.api = api
        self.gcs = gcs
        self._drain_lock = asyncio.Lock()

    async def deliver(self, event_id: str) -> str:
        """Try one event now. Returns "sent", "dropped", "retry" or "busy"."""
        if event_id in self.outbox.in_flight:
            return "busy"
        self.outbox.in_flight.add(event_id)
        try:
            entry = await self.outbox.get(event_id)
            if entry is None:
                return "sent"
            return await self._deliver(entry)
        finally:
            self.outbox.in_flight.discard(event_id)

    async def _deliver(self, e: OutboxEntry) -> str:
        try:
            if e.has_snapshot and not e.snapshot_url:
                data = await asyncio.to_thread(_read, self.outbox.snapshot_path(e.event_id))
                if data is not None:
                    e.snapshot_url = await self.gcs.upload(
                        f"{e.gcs_base}/snapshot.webp", data, "image/webp")
                    await self.outbox.set_url(e.event_id, "snapshot", e.snapshot_url)
            if e.has_clip and not e.clip_url:
                data = await asyncio.to_thread(_read, self.outbox.clip_path(e.event_id))
                if data is not None:
                    e.clip_url = await self.gcs.upload(
                        f"{e.gcs_base}/clip.mp4", data, "video/mp4")
                    await self.outbox.set_url(e.event_id, "clip", e.clip_url)
        except Exception as exc:
            await self.outbox.retry_later(e.event_id, f"upload: {exc}")
            return "retry"

        payload = dict(e.payload)
        payload["client_event_id"] = e.event_id
        # The backend requires a string; an event whose snapshot could not be
        # encoded still goes, with no image, rather than being rejected.
        payload["snapshot_url"] = e.snapshot_url or payload.get("snapshot_url") or ""
        payload["clip_url"] = e.clip_url or payload.get("clip_url")
        result = await self.api.post_event(payload)
        if result == "sent":
            await self.outbox.remove(e.event_id)
        elif result == "rejected":
            await self.outbox.remove(e.event_id, dropped=True)
            return "dropped"
        else:
            await self.outbox.retry_later(e.event_id, "post failed")
        return result if result != "rejected" else "dropped"

    async def drain(self, limit: int = 50) -> int:
        """Deliver every due entry, oldest first. Stops at the first retry so an
        outage costs one failed request per drain, not one per queued event."""
        if self._drain_lock.locked():
            return 0
        async with self._drain_lock:
            sent = 0
            for entry in await self.outbox.due(limit):
                result = await self.deliver(entry.event_id)
                if result == "retry":
                    break
                if result == "sent":
                    sent += 1
            if sent:
                logger.info(f"outbox: delivered {sent} queued event(s)")
            return sent


def _read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


_outbox: EventOutbox | None = None


def get_outbox() -> EventOutbox:
    """The one outbox for this pipeline process (shared by every camera worker)."""
    global _outbox
    if _outbox is None:
        from config import config

        _outbox = EventOutbox(config.outbox_dir, config.outbox_max_rows, config.outbox_max_bytes)
    return _outbox
