"""Redis pub/sub between backend instances.

One backend process used to be enough because both live channels were held
in process memory: dashboard sockets (`app.ws.events`) and edge-box control
sockets (`app.api.agent_control`). With two or more instances, an event
ingested on instance A must reach a browser connected to instance B, and a
live-view offer arriving on A must reach the box whose socket is on B.

Three pieces, all on Redis:

- ``nw:bus:events``: every dashboard broadcast is published here and each
  instance delivers it to its own sockets (including the publisher, so there
  is exactly one delivery path).
- ``nw:bus:inbox:<instance>``: per-instance inbox. A request for a box that
  is connected elsewhere is published to the owning instance's inbox, which
  runs it against the local socket and publishes the reply to the caller's
  inbox.
- ``nw:agent-owner:<agent_id>``: which instance holds that box's control
  socket. Set on connect, refreshed by the socket's re-check loop, removed on
  disconnect (only by the instance that owns it), and allowed to expire if an
  instance dies without cleaning up.

If Redis is down or the listener isn't running, everything degrades to the
single-instance behaviour: local delivery only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable

from app.core.redis import get_redis

logger = logging.getLogger(__name__)

EVENTS_CHANNEL = "nw:bus:events"
OWNER_TTL_SECONDS = 150  # > 2x the control socket's 60s re-check

_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end
return 0
"""

Handler = Callable[[dict], Awaitable[None]]


def inbox(instance_id: str) -> str:
    return f"nw:bus:inbox:{instance_id}"


def owner_key(agent_id) -> str:
    return f"nw:agent-owner:{agent_id}"


class Bus:
    def __init__(self, instance_id: str | None = None):
        self.instance_id = instance_id or uuid.uuid4().hex
        self._handlers: dict[str, Handler] = {}
        self._task: asyncio.Task | None = None
        self._pubsub = None
        self._ready = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._ready.is_set()

    def on(self, kind: str, handler: Handler) -> None:
        """``kind`` is "events" (dashboard broadcasts) or "inbox"."""
        self._handlers[kind] = handler

    async def start(self) -> bool:
        try:
            r = await get_redis()
            self._pubsub = r.pubsub(ignore_subscribe_messages=True)
            await self._pubsub.subscribe(EVENTS_CHANNEL, inbox(self.instance_id))
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus: Redis pub/sub unavailable, single-instance mode (%s)", exc)
            self._pubsub = None
            return False
        self._task = asyncio.create_task(self._listen())
        self._ready.set()
        logger.info("bus: instance %s listening", self.instance_id)
        return True

    async def stop(self) -> None:
        self._ready.clear()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self._pubsub is not None:
            try:
                await self._pubsub.aclose()
            except Exception:  # noqa: BLE001
                pass
        self._task = self._pubsub = None

    async def _listen(self) -> None:
        mine = inbox(self.instance_id)
        while True:
            try:
                msg = await self._pubsub.get_message(timeout=1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — connection blip: back off, resubscribe
                logger.warning("bus: listen error %s", exc)
                self._ready.clear()
                await asyncio.sleep(1)
                try:
                    await self._pubsub.subscribe(EVENTS_CHANNEL, mine)
                    self._ready.set()
                except Exception:  # noqa: BLE001
                    pass
                continue
            if not msg or msg.get("type") != "message":
                continue
            try:
                body = json.loads(msg["data"])
            except (TypeError, ValueError):
                continue
            kind = "events" if msg["channel"] == EVENTS_CHANNEL else "inbox"
            handler = self._handlers.get(kind)
            if handler is not None:
                # Each message runs on its own task: a slow signaling round
                # trip must not hold up dashboard events behind it.
                asyncio.create_task(self._safe(handler, body))

    @staticmethod
    async def _safe(handler: Handler, body: dict) -> None:
        try:
            await handler(body)
        except Exception:  # noqa: BLE001
            logger.exception("bus: handler failed")

    async def publish(self, channel: str, body: dict) -> bool:
        try:
            r = await get_redis()
            await r.publish(channel, json.dumps(body, default=str))
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus: publish to %s failed (%s)", channel, exc)
            return False

    # -- agent ownership -------------------------------------------------

    async def claim(self, agent_id) -> None:
        try:
            r = await get_redis()
            await r.set(owner_key(agent_id), self.instance_id, ex=OWNER_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus: claim %s failed (%s)", agent_id, exc)

    async def release(self, agent_id) -> None:
        try:
            r = await get_redis()
            await r.eval(_RELEASE_LUA, 1, owner_key(agent_id), self.instance_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus: release %s failed (%s)", agent_id, exc)

    async def owner(self, agent_id) -> str | None:
        try:
            r = await get_redis()
            return await r.get(owner_key(agent_id))
        except Exception:  # noqa: BLE001
            return None


bus = Bus()


async def run_once(key: str, ttl_seconds: int) -> bool:
    """True for exactly one instance per ``key`` within ``ttl_seconds``.

    Scheduled jobs run on every instance's scheduler; this makes the sweep or
    digest happen once. Redis down = run anyway (a duplicate sweep is safe,
    a skipped digest is not).
    """
    try:
        r = await get_redis()
        return bool(await r.set(f"nw:once:{key}", bus.instance_id, nx=True, ex=ttl_seconds))
    except Exception:  # noqa: BLE001
        return True
