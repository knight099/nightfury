"""Two backend instances in one process, joined by Redis pub/sub."""
import asyncio
import uuid

import pytest

from app.api.agent_control import ControlRegistry, SignalError
from app.core import bus as bus_module
from app.core.bus import Bus, run_once
from app.ws import events as ws_events


class Box:
    """A box's control socket: answers offers through the registry."""

    def __init__(self, registry, agent_id, reply=None):
        self.registry, self.agent_id, self.sent = registry, agent_id, []
        self.reply = reply

    async def send_json(self, msg):
        self.sent.append(msg)
        if self.reply is not None and msg.get("type") == "signal_offer":
            asyncio.get_running_loop().call_soon(
                self.registry.resolve, self.agent_id, self, msg["request_id"],
                {"request_id": msg["request_id"], **self.reply},
            )


@pytest.fixture
async def two_instances():
    a, b = Bus("inst-a-" + uuid.uuid4().hex[:6]), Bus("inst-b-" + uuid.uuid4().hex[:6])
    assert await a.start() and await b.start()
    ra, rb = ControlRegistry(a), ControlRegistry(b)
    yield ra, rb
    await a.stop()
    await b.stop()


async def test_offer_reaches_the_box_on_the_other_instance(two_instances):
    ra, rb = two_instances
    agent_id = uuid.uuid4()
    box = Box(rb, agent_id, reply={"answer": "v=0 answer"})
    rb.register(agent_id, box)
    await rb.bus.claim(agent_id)

    assert ra.get(agent_id) is None and await ra.is_connected(agent_id)
    reply = await ra.request_signal(agent_id, {"type": "signal_offer", "offer": "v=0 offer"}, timeout=3)
    assert reply["answer"] == "v=0 answer"
    assert box.sent[0]["offer"] == "v=0 offer"

    await ra.send_command(agent_id, {"type": "scan_now"})
    assert box.sent[-1] == {"type": "scan_now"}


async def test_errors_cross_instances_with_their_kind(two_instances):
    ra, rb = two_instances
    agent_id = uuid.uuid4()
    rb.register(agent_id, Box(rb, agent_id, reply={"error": "camera not published"}))
    await rb.bus.claim(agent_id)
    with pytest.raises(SignalError, match="camera not published"):
        await ra.request_signal(agent_id, {"type": "signal_offer", "offer": "x"}, timeout=3)

    silent = uuid.uuid4()
    rb.register(silent, Box(rb, silent))
    await rb.bus.claim(silent)
    with pytest.raises(asyncio.TimeoutError):
        await ra.request_signal(silent, {"type": "signal_offer", "offer": "x"}, timeout=0.3)


async def test_disconnect_releases_only_its_own_claim(two_instances):
    ra, rb = two_instances
    agent_id = uuid.uuid4()
    await rb.bus.claim(agent_id)
    await ra.bus.release(agent_id)          # not A's claim: kept
    assert await ra.is_connected(agent_id)
    await rb.bus.release(agent_id)
    assert not await ra.is_connected(agent_id)
    with pytest.raises(ConnectionError):
        await ra.request_signal(agent_id, {"type": "signal_offer", "offer": "x"}, timeout=1)
    with pytest.raises(ConnectionError):
        await ra.send_command(agent_id, {"type": "scan_now"})


async def test_dashboard_broadcast_reaches_sockets_on_every_instance(monkeypatch):
    """The shared bus publishes; every instance's listener delivers locally."""
    other = Bus("inst-o-" + uuid.uuid4().hex[:6])
    delivered = {"here": [], "there": []}

    async def there(body):
        delivered["there"].append(body["data"])

    other.on("events", there)
    here = Bus("inst-h-" + uuid.uuid4().hex[:6])
    here.on("events", ws_events._deliver_from_bus)
    monkeypatch.setattr(ws_events, "bus", here)

    async def local(org_id, data):
        delivered["here"].append((org_id, data))

    monkeypatch.setattr(ws_events.ws_manager, "broadcast_to_org", local)
    assert await other.start() and await here.start()
    try:
        await ws_events.broadcast_to_org("org-1", {"type": "event", "event": {"site_id": "s"}})
        for _ in range(50):
            if delivered["here"] and delivered["there"]:
                break
            await asyncio.sleep(0.05)
        assert delivered["here"] == [("org-1", {"type": "event", "event": {"site_id": "s"}})]
        assert delivered["there"] == [{"type": "event", "event": {"site_id": "s"}}]
    finally:
        await other.stop()
        await here.stop()


async def test_broadcast_is_local_without_the_bus(monkeypatch):
    got = []

    async def local(org_id, data):
        got.append(org_id)

    monkeypatch.setattr(ws_events.ws_manager, "broadcast_to_org", local)
    assert not ws_events.bus.running
    await ws_events.broadcast_to_org("org-2", {"x": 1})
    assert got == ["org-2"]


async def test_run_once_picks_one_instance():
    key = "test:" + uuid.uuid4().hex
    assert await run_once(key, 5) is True
    assert await run_once(key, 5) is False


async def test_run_once_runs_when_redis_is_down(monkeypatch):
    async def broken():
        raise ConnectionError("redis down")

    monkeypatch.setattr(bus_module, "get_redis", broken)
    assert await run_once("anything", 5) is True
