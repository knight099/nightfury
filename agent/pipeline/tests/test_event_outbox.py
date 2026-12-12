import asyncio
import json
import os
import sqlite3
import time

from event_outbox import EventOutbox, OutboxSender


def _run(coro):
    return asyncio.run(coro)


class FakeGCS:
    def __init__(self, fail: int = 0):
        self.fail = fail
        self.uploads: list[str] = []

    async def upload(self, path, data, content_type):
        if self.fail > 0:
            self.fail -= 1
            raise ConnectionError("gcs down")
        self.uploads.append(path)
        return f"gs://bucket/{path}"


class FakeApi:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.posts: list[dict] = []

    async def post_event(self, payload):
        self.posts.append(payload)
        return self.results.pop(0) if self.results else "sent"


def _payload(cam="cam-1"):
    return {"camera_id": cam, "event_type": "person", "snapshot_url": None, "clip_url": None}


def _ready_now(outbox: EventOutbox) -> None:
    outbox._conn.execute("UPDATE outbox SET next_attempt_at = 0")


def test_persisted_before_any_network(tmp_path):
    ob = EventOutbox(str(tmp_path))
    _run(ob.put("e1", "cam-1", "org/cam-1/e1", _payload(), b"snap", b"clip"))
    assert os.path.exists(ob.snapshot_path("e1"))
    assert os.path.exists(ob.clip_path("e1"))
    stats = _run(ob.stats())
    assert stats["pending"] == 1 and stats["bytes"] == 8 and stats["dropped"] == 0

    # Survives a process restart.
    ob.close()
    ob2 = EventOutbox(str(tmp_path))
    assert _run(ob2.get("e1")).has_clip


def test_delivery_uploads_then_posts_with_client_event_id(tmp_path):
    ob = EventOutbox(str(tmp_path))
    gcs, api = FakeGCS(), FakeApi()
    _run(ob.put("e1", "cam-1", "org/cam-1/e1", _payload(), b"snap", b"clip"))
    assert _run(OutboxSender(ob, api, gcs).deliver("e1")) == "sent"
    assert gcs.uploads == ["org/cam-1/e1/snapshot.webp", "org/cam-1/e1/clip.mp4"]
    post = api.posts[0]
    assert post["client_event_id"] == "e1"
    assert post["snapshot_url"] == "gs://bucket/org/cam-1/e1/snapshot.webp"
    assert post["clip_url"] == "gs://bucket/org/cam-1/e1/clip.mp4"
    assert _run(ob.stats())["pending"] == 0
    assert not os.path.exists(os.path.join(ob.media_dir, "e1"))


def test_upload_failure_keeps_event_and_resumes_without_reupload(tmp_path):
    ob = EventOutbox(str(tmp_path))
    gcs = FakeGCS()
    api = FakeApi(results=["retry", "sent"])
    sender = OutboxSender(ob, api, gcs)
    _run(ob.put("e1", "cam-1", "b", _payload(), b"snap", None))

    # Backend down for the POST: snapshot URL is kept, event stays.
    assert _run(sender.deliver("e1")) == "retry"
    entry = _run(ob.get("e1"))
    assert entry.snapshot_url == "gs://bucket/b/snapshot.webp"
    assert entry.attempts == 1
    assert not os.path.exists(ob.snapshot_path("e1"))  # local copy freed

    # Not due yet (backoff), so drain skips it.
    assert _run(sender.drain()) == 0
    _ready_now(ob)
    assert _run(sender.drain()) == 1
    assert len(gcs.uploads) == 1  # snapshot uploaded exactly once
    assert len(api.posts) == 2
    assert api.posts[1]["client_event_id"] == "e1"


def test_gcs_failure_retries_later(tmp_path):
    ob = EventOutbox(str(tmp_path))
    sender = OutboxSender(ob, FakeApi(), FakeGCS(fail=1))
    _run(ob.put("e1", "cam-1", "b", _payload(), b"snap", None))
    assert _run(sender.deliver("e1")) == "retry"
    assert _run(ob.get("e1")).snapshot_url is None
    _ready_now(ob)
    assert _run(sender.drain()) == 1


def test_rejected_event_is_dropped_and_counted(tmp_path):
    ob = EventOutbox(str(tmp_path))
    sender = OutboxSender(ob, FakeApi(results=["rejected"]), FakeGCS())
    _run(ob.put("e1", "cam-1", "b", _payload(), b"snap", None))
    assert _run(sender.deliver("e1")) == "dropped"
    stats = _run(ob.stats())
    assert stats["pending"] == 0 and stats["dropped"] == 1


def test_drain_stops_at_first_retry(tmp_path):
    ob = EventOutbox(str(tmp_path))
    api = FakeApi(results=["retry"])
    for i in range(5):
        _run(ob.put(f"e{i}", "cam-1", "b", _payload(), None, None))
    assert _run(OutboxSender(ob, api, FakeGCS()).drain()) == 0
    assert len(api.posts) == 1


def test_byte_cap_sheds_oldest_clips_first_then_events(tmp_path):
    ob = EventOutbox(str(tmp_path), max_bytes=25)
    _run(ob.put("old", "cam-1", "b", _payload(), b"s" * 5, b"c" * 10))
    time.sleep(0.01)
    _run(ob.put("new", "cam-1", "b", _payload(), b"s" * 5, b"c" * 10))
    old = _run(ob.get("old"))
    assert not old.has_clip and old.has_snapshot  # clip shed, event kept
    assert _run(ob.get("new")).has_clip
    assert _run(ob.stats())["dropped"] == 0

    ob.max_bytes = 5
    time.sleep(0.01)
    _run(ob.put("newest", "cam-1", "b", _payload(), b"s" * 5, None))
    assert _run(ob.get("old")) is None
    assert _run(ob.get("new")) is None
    assert _run(ob.get("newest")) is not None
    assert _run(ob.stats())["dropped"] == 2


def test_row_cap(tmp_path):
    ob = EventOutbox(str(tmp_path), max_rows=2)
    for i in range(4):
        _run(ob.put(f"e{i}", "cam-1", "b", _payload(), None, None))
        time.sleep(0.005)
    stats = _run(ob.stats())
    assert stats["pending"] == 2 and stats["dropped"] == 2
    assert _run(ob.get("e3")) is not None


def test_in_flight_event_is_not_delivered_twice(tmp_path):
    ob = EventOutbox(str(tmp_path))
    api = FakeApi()
    _run(ob.put("e1", "cam-1", "b", _payload(), None, None))
    ob.in_flight.add("e1")
    assert _run(OutboxSender(ob, api, FakeGCS()).deliver("e1")) == "busy"
    assert api.posts == []


def test_legacy_queue_import(tmp_path):
    legacy = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO events (payload) VALUES (?)",
        (json.dumps({"camera_id": "cam-1", "snapshot_url": "gs://x/s.webp", "clip_url": None}),),
    )
    conn.commit()
    conn.close()

    ob = EventOutbox(str(tmp_path / "outbox"))
    assert _run(ob.import_legacy(str(legacy))) == 1
    assert not legacy.exists()
    api = FakeApi()
    assert _run(OutboxSender(ob, api, FakeGCS()).drain()) == 1
    assert api.posts[0]["snapshot_url"] == "gs://x/s.webp"
    assert api.posts[0]["client_event_id"]
