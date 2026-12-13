"""Control WebSocket for edge-box agents.

Edge boxes sit behind NAT with no inbound ports, so instead of Backend
proxying WebRTC signaling to an always-on relay VM (the existing
Worker-VM-fallback path in `cameras.camera_webrtc_offer`), an edge-box agent
keeps one persistent outbound WebSocket open to Backend. When someone
requests live view for a camera served by that agent, Backend pushes the
WebRTC offer down this socket and relays back the answer.

Scoped to WebRTC signaling only — heartbeat stays on the existing
`POST /internal/heartbeat` (Task 2); multiplexing both concerns over one
socket isn't needed here and would require the pipeline sidecar to route
its own heartbeat through the Go agent's socket.
"""
import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core import edge_protocol
from app.core.bus import Bus, inbox
from app.core.bus import bus as default_bus
from app.core.database import async_session_factory
from app.services import agent_power
from app.services.agent_auth import resolve_agent_by_token

logger = logging.getLogger(__name__)

router = APIRouter()

# How often an open control socket re-checks its device token.
RECHECK_SECONDS = 60


class SignalError(Exception):
    """The agent replied to a signaling request with an explicit error.

    Distinct from ConnectionError (socket gone) and asyncio.TimeoutError (no
    reply at all): this is a fast, definitive "I can't serve this" from the
    edge box, e.g. the camera isn't published locally.
    """


class ControlRegistry:
    """Tracks open agent control sockets and brokers signaling round-trips.

    Wire protocol (both directions, JSON over the control WebSocket):

    - Backend → agent: ``{"type": "signal_offer", "request_id": str,
      "camera_id": str, "view_token": str, "offer": <SDP string>}``
    - Agent → backend: ``{"type": "signal_answer", "request_id": str,
      "answer": <SDP string>}`` on success, or
      ``{"type": "signal_answer", "request_id": str, "error": str}`` on any
      failure.

    ``offer``/``answer`` are RAW SDP STRINGS — the same representation the
    relay HTTP path and the browser already use (see
    ``schemas.camera.WebRTCOfferRequest.offer``), never marshalled
    RTCSessionDescription objects.
    """

    def __init__(self, bus: Bus | None = None):
        self._conns: dict[uuid.UUID, WebSocket] = {}
        self._pending: dict[str, tuple[WebSocket, asyncio.Future]] = {}
        # Requests this instance forwarded to the instance holding the box.
        self._remote: dict[str, asyncio.Future] = {}
        self.bus = bus or default_bus
        if bus is not None:
            # Only a registry bound explicitly to a bus answers its inbox
            # (the module-level one, or a test's second "instance").
            bus.on("inbox", self._on_inbox)

    def register(self, agent_id: uuid.UUID, ws: WebSocket) -> None:
        self._conns[agent_id] = ws

    def unregister(self, agent_id: uuid.UUID, ws: WebSocket) -> None:
        if self.get(agent_id) is ws:
            self._conns.pop(agent_id, None)

    def get(self, agent_id: uuid.UUID) -> WebSocket | None:
        """This instance's socket for the box, if it holds one."""
        return self._conns.get(agent_id)

    async def is_connected(self, agent_id: uuid.UUID) -> bool:
        """True if the box's control socket is open on any backend instance."""
        if self.get(agent_id) is not None:
            return True
        return (await self._remote_owner(agent_id)) is not None

    async def _remote_owner(self, agent_id: uuid.UUID) -> str | None:
        if not self.bus.running:
            return None
        owner = await self.bus.owner(agent_id)
        # Our own id with no local socket is a stale claim, not a live box.
        return owner if owner and owner != self.bus.instance_id else None

    async def request_signal(self, agent_id: uuid.UUID, msg: dict, timeout: float = 10.0) -> dict:
        """Push a signaling message to an agent and await its signal_answer.

        Works whichever backend instance holds the box's socket. Raises
        ConnectionError if the agent is not connected anywhere or the send
        fails, SignalError if the agent replied with an explicit ``error``
        field (fast failure, no timeout wait), and asyncio.TimeoutError if no
        reply arrives within ``timeout``.
        """
        if self.get(agent_id) is None:
            return await self._forward(agent_id, "signal", msg, timeout)
        return await self._local_signal(agent_id, msg, timeout)

    async def _local_signal(self, agent_id: uuid.UUID, msg: dict, timeout: float) -> dict:
        ws = self.get(agent_id)
        if ws is None:
            raise ConnectionError("agent not connected")
        request_id = str(uuid.uuid4())
        msg["request_id"] = request_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = (ws, fut)
        try:
            try:
                await ws.send_json(msg)
            except asyncio.TimeoutError:
                raise
            except Exception as e:
                # Covers the TOCTOU window between the registry.get() check
                # in the caller and this send: the agent's socket can have
                # gone away in between (e.g. Starlette's
                # "Cannot call send once a close message has been sent").
                # Normalize any such transport failure to ConnectionError so
                # callers only need to handle one exception type.
                raise ConnectionError(f"agent socket send failed: {e}") from e
            payload = await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(request_id, None)

        # The agent always replies, even on failure, with an explicit
        # {"error": "..."} field — surface that as an immediate failure
        # rather than making callers wait out the full timeout.
        if payload.get("error"):
            raise SignalError(str(payload["error"]))
        if not payload.get("answer"):
            raise SignalError("agent returned no answer")
        return payload

    async def send_command(self, agent_id: uuid.UUID, msg: dict) -> None:
        """Push a fire-and-forget command to an agent.

        Distinct from request_signal, which is a WebRTC round-trip and
        insists on an `answer` in the reply. Commands like scan_now have no
        synchronous result — discovery lands later via
        POST /api/agents/me/discovered — so waiting for one would guarantee
        a timeout on every call. When the socket is on another instance, that
        instance confirms the send (not the box's result).
        """
        if self.get(agent_id) is None:
            await self._forward(agent_id, "command", msg, 5.0)
            return
        await self._local_command(agent_id, msg)

    async def _local_command(self, agent_id: uuid.UUID, msg: dict) -> None:
        ws = self.get(agent_id)
        if ws is None:
            raise ConnectionError("agent not connected")
        try:
            await ws.send_json(msg)
        except Exception as e:
            raise ConnectionError(f"agent socket send failed: {e}") from e

    def resolve(self, agent_id: uuid.UUID, ws: WebSocket, request_id: str, payload: dict) -> None:
        pending = self._pending.get(request_id)
        if pending is None or pending[0] is not ws or self.get(agent_id) is not ws:
            return
        future = pending[1]
        if not future.done():
            future.set_result(payload)

    # -- cross-instance routing ------------------------------------------

    async def _forward(self, agent_id: uuid.UUID, op: str, msg: dict, timeout: float) -> dict:
        owner = await self._remote_owner(agent_id)
        if owner is None:
            raise ConnectionError("agent not connected")
        rid = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._remote[rid] = fut
        try:
            sent = await self.bus.publish(inbox(owner), {
                "op": op, "rid": rid, "reply_to": self.bus.instance_id,
                "agent_id": str(agent_id), "msg": msg, "timeout": timeout,
            })
            if not sent:
                raise ConnectionError("bus publish failed")
            # A little longer than the remote side's own wait, so its
            # timeout reply arrives before ours fires.
            reply = await asyncio.wait_for(fut, timeout=timeout + 2.0)
        finally:
            self._remote.pop(rid, None)
        if reply.get("ok"):
            return reply.get("payload") or {}
        kind, err = reply.get("error_kind"), str(reply.get("error") or "")
        if kind == "signal":
            raise SignalError(err)
        if kind == "timeout":
            raise asyncio.TimeoutError(err)
        raise ConnectionError(err or "agent not connected")

    async def _on_inbox(self, body: dict) -> None:
        if body.get("op") == "reply":
            fut = self._remote.get(str(body.get("rid")))
            if fut is not None and not fut.done():
                fut.set_result(body)
            return
        op, reply_to = body.get("op"), body.get("reply_to")
        if op not in ("signal", "command") or not isinstance(reply_to, str) or not isinstance(body.get("msg"), dict):
            return
        reply: dict = {"op": "reply", "rid": body.get("rid")}
        try:
            agent_id = uuid.UUID(str(body.get("agent_id")))
            if op == "signal":
                timeout = min(float(body.get("timeout") or 10.0), 30.0)
                reply["payload"] = await self._local_signal(agent_id, body["msg"], timeout)
            else:
                await self._local_command(agent_id, body["msg"])
            reply["ok"] = True
        except SignalError as e:
            reply.update(ok=False, error_kind="signal", error=str(e))
        except asyncio.TimeoutError:
            reply.update(ok=False, error_kind="timeout", error="agent did not answer")
        except (ConnectionError, ValueError) as e:
            reply.update(ok=False, error_kind="connection", error=str(e))
        await self.bus.publish(inbox(reply_to), reply)


registry = ControlRegistry(default_bus)


async def _authenticate_ws(token: str) -> uuid.UUID | None:
    """Resolve a paired agent's id from a device token.

    Shares `app.services.agent_auth.resolve_agent_by_token` with the HTTP
    dependencies so this path also gets the indexed lookup rather than an
    O(N_agents) Argon2 scan.

    Returns the id rather than the ORM object: the session closes here, and
    committing the possible device_token_id backfill expires the instance's
    attributes, so the object must not outlive the session.
    """
    async with async_session_factory() as db:
        agent = await resolve_agent_by_token(db, token)
        if agent is None:
            return None
        agent_id = agent.id
        # resolve_agent_by_token may backfill device_token_id; this session
        # is ours, so commit that before it's discarded.
        await db.commit()
        return agent_id


def _bearer_token(websocket: WebSocket) -> str:
    """Extract the device token from the upgrade request's Authorization header.

    The token is deliberately NOT accepted as a query parameter: query-string
    secrets end up in access logs, proxy logs and APM traces. The only client
    of this endpoint is the Go agent (agent/internal/control/client.go), which
    sets this header on the WebSocket handshake — no browser is involved, so
    the usual "browsers can't set WS headers" constraint does not apply.
    """
    header = websocket.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return ""
    return header[7:].strip()


@router.websocket("/api/agents/me/control")
async def agent_control_socket(websocket: WebSocket):
    if edge_protocol.parse_protocol(websocket.headers.get(edge_protocol.HEADER)) is None:
        # 4426 mirrors HTTP 426: the box (or backend) needs an upgrade.
        await websocket.close(code=4426)
        return
    token = _bearer_token(websocket)
    agent_id = await _authenticate_ws(token) if token else None
    if agent_id is None:
        await websocket.close(code=4401)
        return

    await websocket.accept()
    registry.register(agent_id, websocket)
    # Tell the other backend instances this box's socket lives here.
    await registry.bus.claim(agent_id)

    async def recheck() -> None:
        # A revoked or re-paired device token must also end this socket, not
        # only the next HTTP call: it carries live-view signaling.
        while True:
            await asyncio.sleep(RECHECK_SECONDS)
            await registry.bus.claim(agent_id)  # refresh before the claim expires
            try:
                still = await _authenticate_ws(token)
            except Exception:  # noqa: BLE001 — DB blip: keep the socket, retry next round
                continue
            if still != agent_id:
                await websocket.close(code=4401)
                return

    checker = asyncio.create_task(recheck())
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") == "heartbeat":
                # Liveness ping only — real heartbeat reporting stays on
                # POST /internal/heartbeat (Task 2).
                continue
            if data.get("type") == "power":
                # A customer's own PC going to sleep / being stopped / waking.
                try:
                    async with async_session_factory() as db:
                        await agent_power.record_notice(db, agent_id, data)
                except Exception:  # noqa: BLE001 — never drop the socket over it
                    logger.exception("power notice from agent %s not recorded", agent_id)
                continue
            if data.get("type") == "signal_answer" and isinstance(data.get("request_id"), str):
                registry.resolve(agent_id, websocket, data["request_id"], data)
    except (WebSocketDisconnect, RuntimeError):
        pass  # RuntimeError: receive after the checker closed the socket
    finally:
        checker.cancel()
        registry.unregister(agent_id, websocket)
        if registry.get(agent_id) is None:
            await registry.bus.release(agent_id)
