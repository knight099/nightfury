"""Open WebSockets re-check their credentials, not only at connect."""
import asyncio
import uuid

import pytest
from starlette.websockets import WebSocketDisconnect

from app.api import agent_control
from app.core.edge_protocol import HEADER
from app.ws import events as ws_events


class FakeSocket:
    def __init__(self, headers=None):
        self.client = type("C", (), {"host": "1.2.3.4"})()
        self.headers = {"user-agent": "ua", **(headers or {})}
        self.closed_with = None
        self._closed = asyncio.Event()

    async def accept(self):
        pass

    async def close(self, code=1000, reason=None):
        self.closed_with = code
        self._closed.set()

    async def receive_text(self):
        await self._closed.wait()
        raise WebSocketDisconnect(self.closed_with or 1000)

    async def send_json(self, data):
        pass


@pytest.fixture
def fast_recheck(monkeypatch):
    monkeypatch.setattr(ws_events, "RECHECK_SECONDS", 0.01)
    monkeypatch.setattr(agent_control, "RECHECK_SECONDS", 0.01)


def _session(role="owner"):
    return {"org_id": "org-1", "role": role, "user_id": str(uuid.uuid4())}


async def _run_events_socket(monkeypatch, sessions, scopes):
    """sessions/scopes: what successive validate/scope calls return."""
    calls = {"validate": [], "connected": 0, "disconnected": 0}

    async def validate(token, ip, ua, touch=True):
        calls["validate"].append(touch)
        return sessions.pop(0) if len(sessions) > 1 else sessions[0]

    async def scope(user_id):
        return scopes.pop(0) if len(scopes) > 1 else scopes[0]

    async def connect(ws, org, site_ids):
        calls["connected"] += 1

    monkeypatch.setattr(ws_events.session_manager, "validate_session", validate)
    monkeypatch.setattr(ws_events, "_load_site_scope", scope)
    monkeypatch.setattr(ws_events.ws_manager, "connect", connect)
    monkeypatch.setattr(ws_events.ws_manager, "disconnect",
                        lambda ws, org: calls.__setitem__("disconnected", calls["disconnected"] + 1))
    sock = FakeSocket()
    await asyncio.wait_for(ws_events.websocket_events(sock, token="t"), 2)
    return sock, calls


async def test_logged_out_session_closes_feed(monkeypatch, fast_recheck):
    sock, calls = await _run_events_socket(monkeypatch, [_session(), _session(), None], [["s1"]])
    assert sock.closed_with == 4001
    assert calls["validate"][0] is True          # connect counts as activity
    assert set(calls["validate"][1:]) == {False}  # re-checks do not
    assert calls["disconnected"] == 1


async def test_site_access_change_closes_feed(monkeypatch, fast_recheck):
    sock, _ = await _run_events_socket(monkeypatch, [_session()], [["s1"], ["s1"], ["s2"]])
    assert sock.closed_with == 4003


async def test_control_socket_closes_when_token_revoked(monkeypatch, fast_recheck):
    agent_id = uuid.uuid4()
    answers = [agent_id, agent_id, None]

    async def auth(token):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(agent_control, "_authenticate_ws", auth)
    sock = FakeSocket({"authorization": "Bearer tok", HEADER: "1"})
    await asyncio.wait_for(agent_control.agent_control_socket(sock), 2)
    assert sock.closed_with == 4401
    assert agent_control.registry.get(agent_id) is None


async def test_control_socket_rejects_unsupported_protocol(monkeypatch):
    sock = FakeSocket({"authorization": "Bearer tok", HEADER: "9"})
    await agent_control.agent_control_socket(sock)
    assert sock.closed_with == 4426


async def test_control_socket_records_power_notices(monkeypatch):
    """The box's power notices reach agent_power; junk never drops the socket."""
    agent_id = uuid.uuid4()
    seen = []

    async def auth(token):
        return agent_id

    async def record(db, aid, data):
        seen.append((aid, data["state"]))
        if data["state"] == "off":
            raise RuntimeError("db blip")
        return True

    monkeypatch.setattr(agent_control, "_authenticate_ws", auth)
    monkeypatch.setattr(agent_control.agent_power, "record_notice", record)

    class Sock(FakeSocket):
        def __init__(self, msgs, **kw):
            super().__init__(**kw)
            self.msgs = list(msgs)

        async def receive_text(self):
            if self.msgs:
                return self.msgs.pop(0)
            raise WebSocketDisconnect(1000)

    msgs = ['{"type":"power","state":"asleep"}', "not json", '{"type":"power","state":"off"}',
            '{"type":"power","state":"awake","slept_seconds":60}']
    sock = Sock(msgs, headers={"authorization": "Bearer tok", HEADER: "1"})
    await asyncio.wait_for(agent_control.agent_control_socket(sock), 2)
    assert seen == [(agent_id, "asleep"), (agent_id, "off"), (agent_id, "awake")]
