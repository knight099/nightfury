"""POST /api/edge/vision/openai — OpenAI calls on behalf of edge boxes."""
import base64
import json
import uuid

import httpx
import pytest

from app.config import settings
from app.models.agent import Agent
from app.services import openai_vision
from app.services.device_token_service import DeviceTokenService

JPEG = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode()


async def _agent(db_session, org):
    token, hashed, _ = DeviceTokenService.mint()
    a = Agent(org_id=org.id, machine_id=f"m-{uuid.uuid4().hex[:8]}", pubkey="pk",
              device_token_hash=hashed, status="active")
    db_session.add(a)
    await db_session.flush()
    return token


@pytest.fixture
def openai_up(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-local")
    seen = {}

    def handler(req):
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"events": []}'}}],
                                         "usage": {"total_tokens": 42}})

    real = httpx.AsyncClient
    monkeypatch.setattr(openai_vision.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return seen


@pytest.mark.asyncio
async def test_happy_path(client, db_session, test_org, openai_up):
    token = await _agent(db_session, test_org)
    r = await client.post("/api/edge/vision/openai", headers={"Authorization": f"Bearer {token}"},
                          json={"prompt": "what is here", "images": [JPEG]})
    assert r.status_code == 200, r.text
    assert r.json()["text"] == '{"events": []}'
    assert r.json()["usage"]["total_tokens"] == 42
    assert openai_up["auth"] == "Bearer sk-test-local"
    body = openai_up["body"]
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_requires_device_token(client, openai_up):
    r = await client.post("/api/edge/vision/openai", json={"prompt": "p", "images": [JPEG]})
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_503_without_key(client, db_session, test_org, monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "")
    token = await _agent(db_session, test_org)
    r = await client.post("/api/edge/vision/openai", headers={"Authorization": f"Bearer {token}"},
                          json={"prompt": "p", "images": [JPEG]})
    assert r.status_code == 503


@pytest.mark.asyncio
async def test_rejects_non_jpeg(client, db_session, test_org, openai_up):
    token = await _agent(db_session, test_org)
    r = await client.post("/api/edge/vision/openai", headers={"Authorization": f"Bearer {token}"},
                          json={"prompt": "p", "images": [base64.b64encode(b"GIF89a").decode()]})
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_daily_cap(client, db_session, test_org, openai_up, monkeypatch):
    monkeypatch.setattr(settings, "openai_edge_daily_cap_per_agent", 2)
    token = await _agent(db_session, test_org)
    h = {"Authorization": f"Bearer {token}"}
    codes = [(await client.post("/api/edge/vision/openai", headers=h,
                                json={"prompt": "p", "images": [JPEG]})).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


@pytest.mark.asyncio
async def test_upstream_error_is_503(client, db_session, test_org, monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-local")
    real = httpx.AsyncClient
    monkeypatch.setattr(openai_vision.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(500)), **kw))
    token = await _agent(db_session, test_org)
    r = await client.post("/api/edge/vision/openai", headers={"Authorization": f"Bearer {token}"},
                          json={"prompt": "p", "images": [JPEG]})
    assert r.status_code == 503
