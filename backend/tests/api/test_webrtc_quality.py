"""Live view quality reaches the edge box in the signal_offer."""
import pytest

from app.api import cameras as cameras_api
from tests.api.test_security_fixes import _agent, _camera, _site


@pytest.mark.parametrize("sent,forwarded,status", [
    ({}, "main", 200),
    ({"quality": "sub"}, "sub", 200),
    ({"quality": "main"}, "main", 200),
    ({"quality": "4k"}, None, 422),
])
async def test_offer_forwards_quality(auth_client, db_session, test_org, monkeypatch, sent, forwarded, status):
    agent, _ = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, await _site(db_session, test_org), agent)
    captured = {}

    async def fake_request_signal(agent_id, msg, timeout=10.0):
        captured.update(msg)
        return {"answer": "v=0"}

    monkeypatch.setattr(cameras_api.control_registry, "get", lambda agent_id: object())
    monkeypatch.setattr(cameras_api.control_registry, "request_signal", fake_request_signal)
    resp = await auth_client.post(f"/api/cameras/{cam.id}/webrtc-offer", json={"offer": "v=0", **sent})
    assert resp.status_code == status, resp.text
    if forwarded:
        assert captured["quality"] == forwarded
        assert captured["type"] == "signal_offer"
