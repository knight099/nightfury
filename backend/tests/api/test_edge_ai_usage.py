"""Edge boxes report provider token usage in heartbeats; the backend stores and reports it."""
import pytest
from sqlalchemy import select

from app.config import settings
from app.models.edge_ai_usage import EdgeAIUsage
from tests.api.test_security_fixes import _agent, _camera, _org, _site


@pytest.mark.asyncio
async def test_heartbeat_usage_stored_with_cost_and_scoped_to_own_cameras(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "vision_price_per_mtok", {"gemini-2.5-flash": [0.30, 2.50], "gemini": [9, 9]})
    org_a, org_b = await _org(db_session, "A"), await _org(db_session, "B")
    site_a = await _site(db_session, org_a)
    agent_a, token = await _agent(db_session, org_a)
    own = await _camera(db_session, org_a, site_a, agent_a)
    foreign = await _camera(db_session, org_b, await _site(db_session, org_b))
    usage = [{"provider": "gemini", "model": "gemini-2.5-flash", "calls": 3,
              "input_tokens": 1_000_000, "output_tokens": 100_000}]
    resp = await client.post("/internal/heartbeat", headers={"Authorization": f"Bearer {token}"}, json={
        "worker_id": "box",
        "cameras": [
            {"camera_id": str(own.id), "status": "online", "ai_usage": usage},
            {"camera_id": str(foreign.id), "status": "online", "ai_usage": usage},
            {"camera_id": str(own.id), "status": "online", "ai_usage": [{"calls": "x"}, {"calls": 0}]},
        ],
    })
    assert resp.status_code == 200, resp.text
    rows = (await db_session.execute(select(EdgeAIUsage))).scalars().all()
    assert len(rows) == 1
    r = rows[0]
    assert r.camera_id == own.id and r.org_id == org_a.id and r.calls == 3
    assert r.cost_usd == pytest.approx(0.30 + 0.25)   # longest prefix wins


@pytest.mark.asyncio
async def test_ai_usage_report_includes_edge_section(auth_client, db_session, test_org, test_user):
    from datetime import datetime, timezone
    site = await _site(db_session, test_org)
    agent, _ = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, site, agent)
    db_session.add(EdgeAIUsage(org_id=test_org.id, site_id=site.id, camera_id=cam.id, provider="openai",
                               model="gpt-4.1-mini", calls=2, input_tokens=1000, output_tokens=50,
                               cost_usd=0.00048, bucket_at=datetime.now(timezone.utc)))
    await db_session.flush()
    r = await auth_client.get("/api/settings/ai-usage")
    assert r.status_code == 200, r.text
    edge = r.json()["edge"]
    assert edge["calls"] == 2 and edge["by_camera"][0]["camera_id"] == str(cam.id)
    assert edge["by_camera"][0]["provider"] == "openai"


@pytest.mark.asyncio
async def test_edge_report_reprices_from_tokens_and_flags_unpriced(auth_client, db_session, test_org, monkeypatch):
    from datetime import datetime, timezone
    site = await _site(db_session, test_org)
    agent, _ = await _agent(db_session, test_org)
    cam = await _camera(db_session, test_org, site, agent)
    now = datetime.now(timezone.utc)
    db_session.add_all([
        EdgeAIUsage(org_id=test_org.id, site_id=site.id, camera_id=cam.id, provider="gemini",
                    model="gemini-2.5-flash", calls=1, input_tokens=1_000_000, output_tokens=0,
                    cost_usd=99.0, bucket_at=now),          # stale write-time price
        EdgeAIUsage(org_id=test_org.id, site_id=site.id, camera_id=cam.id, provider="gemini",
                    model="gemini-9-ultra", calls=1, input_tokens=500, output_tokens=5, cost_usd=0.0,
                    bucket_at=now),
    ])
    await db_session.flush()
    monkeypatch.setattr(settings, "vision_price_per_mtok", {"gemini-2.5-flash": [0.30, 2.50]})
    edge = (await auth_client.get("/api/settings/ai-usage")).json()["edge"]
    assert edge["cost_usd"] == pytest.approx(0.30)
    assert edge["unpriced_models"] == ["gemini-9-ultra"]
    assert edge["calls"] == 2
