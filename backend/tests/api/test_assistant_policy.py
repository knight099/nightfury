"""Security contracts for approval, model calls and agent control."""
import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.api.agent_control import ControlRegistry
from app.config import settings
from app.models.alert_rule import AlertRule
from app.models.user import User
from app.schemas.assistant import AssistantMessageRequest
from app.services.assistant import loop, registry
from app.services.assistant.proposals import AssistantAlert, create_proposal


def alert():
    return dict(name="Entry", notify_channels=["email"],
                notify_contacts=[{"type": "email", "value": "ops@example.com"}])


async def proposal(db, user, **changes):
    ctx = registry.ToolContext(db, user, user.org_id, uuid.uuid4())
    return await create_proposal(ctx, "alert_rule", alert() | changes, None)


async def test_owner_only_and_apply_once(db_session, test_user, auth_client):
    p = await proposal(db_session, test_user)
    assert "ops@example.com" in p.summary
    url = f"/api/assistant/proposals/{p.id}"
    other = User(org_id=test_user.org_id, role="owner", name="Other",
                 username="other", password_hash="unused")
    db_session.add(other)
    await db_session.flush()
    p.user_id = other.id
    await db_session.flush()
    for action in ("apply", "reject"):
        assert (await auth_client.post(f"{url}/{action}")).status_code == 404
    p.user_id = test_user.id
    await db_session.flush()
    for _ in range(2):
        assert (await auth_client.post(f"{url}/apply")).status_code == 200
    assert len((await db_session.scalars(select(AlertRule))).all()) == 1
    assert (await auth_client.post(f"{url}/reject")).status_code == 409


async def test_apply_rechecks_permissions(db_session, test_user, auth_client):
    p = await proposal(db_session, test_user)
    url = f"/api/assistant/proposals/{p.id}/apply"
    test_user.sites_access = [uuid.uuid4()]
    assert (await auth_client.post(url)).status_code == 403
    test_user.sites_access = []
    p.payload = p.payload | {"cameras": [str(uuid.uuid4())]}
    p.payload_digest = None  # isolate the permission re-check from the digest check
    await db_session.flush()
    assert (await auth_client.post(url)).status_code == 404
    assert not (await db_session.scalars(select(AlertRule))).all()


async def test_old_card_requires_reconfirmation(db_session, test_user, auth_client):
    p = await proposal(db_session, test_user)
    p.summary = "Notify by email"
    await db_session.flush()
    assert (await auth_client.post(f"/api/assistant/proposals/{p.id}/apply")).status_code == 409


@pytest.mark.parametrize("contact", [
    {"type": "sms", "value": "123"}, {"type": "email", "value": ""},
    {"type": "email", "value": "a\nb"}, {},
])
def test_invalid_delivery(contact):
    with pytest.raises(ValidationError):
        AssistantAlert.model_validate(alert() | {"notify_contacts": [contact]})


@pytest.mark.parametrize("message", ["", "   ", "x" * 8001])
def test_input_limits(message):
    with pytest.raises(ValidationError):
        AssistantMessageRequest(message=message)


async def test_tool_failure_is_private(monkeypatch):
    tool = AsyncMock(side_effect=RuntimeError("private provider diagnostic"))
    monkeypatch.setitem(registry._REGISTRY, "fake", tool)
    assert await registry.dispatch("fake", {}, None) == {"error": "Tool unavailable"}


async def test_oversized_batch_runs_no_tools(monkeypatch):
    dispatch = AsyncMock()
    monkeypatch.setattr(loop, "dispatch", dispatch)
    monkeypatch.setattr(loop, "_function_calls", lambda _: [object()] * (loop.MAX_TOOL_CALLS + 1))
    result = await loop.run_turn(client=AsyncMock(), spend=AsyncMock(),
                                 ctx=SimpleNamespace(org_id=uuid.uuid4()), history=[], user_message="test")
    assert result.stopped_early
    dispatch.assert_not_called()


async def test_signal_bound_to_original_connection():
    agents = ControlRegistry()
    agent, other = uuid.uuid4(), uuid.uuid4()
    ws, second = AsyncMock(), AsyncMock()
    agents.register(agent, ws)
    agents.register(other, second)
    msg = {}
    task = asyncio.create_task(agents.request_signal(agent, msg))
    await asyncio.sleep(0)
    agents.resolve(other, second, msg["request_id"], {"answer": "wrong"})
    agents.resolve(agent, ws, msg["request_id"], {"answer": "right"})
    assert (await task)["answer"] == "right"
    replacement = AsyncMock()
    agents.register(agent, replacement)
    agents.unregister(agent, ws)
    assert agents.get(agent) is replacement


async def test_api_browser_policy(auth_client):
    url = "/api/alerts/rules"
    resp = await auth_client.get(url, headers={"Origin": "https://untrusted.invalid"})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"
    allowed = settings.browser_origins[0]
    resp = await auth_client.get(url, headers={"Origin": allowed})
    assert resp.headers["access-control-allow-origin"] == allowed


async def test_validation_does_not_echo_inputs(auth_client):
    response = await auth_client.post("/api/auth/login", json={"username": ["private-value"]})
    assert response.status_code == 422
    assert "private-value" not in response.text


async def test_webhook_contacts_checked_on_create_and_edit(auth_client):
    bad = [{"type": "webhook", "value": "file:///invalid"}]
    url = "/api/alerts/rules"
    assert (await auth_client.post(url, json=alert() | {"notify_contacts": bad})).status_code == 400
    created = await auth_client.post(url, json=alert())
    assert created.status_code == 201
    assert "webhook_secret" not in created.json()
    edited = await auth_client.patch(f"{url}/{created.json()['id']}", json={"notify_contacts": bad})
    assert edited.status_code == 400


async def test_signing_key_requires_explicit_scoped_admin_request(auth_client, test_user):
    created = await auth_client.post("/api/alerts/rules", json=alert())
    url = f"/api/alerts/rules/{created.json()['id']}/webhook-secret"
    response = await auth_client.post(url)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["webhook_secret"] not in (await auth_client.get("/api/alerts/rules")).text
    test_user.sites_access = [uuid.uuid4()]
    assert (await auth_client.post(url)).status_code == 404
    test_user.role = "viewer"
    assert (await auth_client.post(url)).status_code == 403
