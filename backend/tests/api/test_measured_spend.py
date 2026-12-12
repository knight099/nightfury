"""Setup runs and Gemini alert checks replace their estimated charge with the
provider-reported cost and record it per camera."""
import pytest
from sqlalchemy import select

from app.config import settings
from app.models.camera_setup import CameraSetupProposal, SetupRun
from app.models.edge_ai_usage import EdgeAIUsage
from app.services import ai_spend
from tests.api.test_security_fixes import _agent, _camera, _org, _site


class FakeRedis:
    def __init__(self):
        self.v = {}

    async def incrbyfloat(self, k, a):
        self.v[k] = self.v.get(k, 0.0) + a
        return self.v[k]

    async def expire(self, k, s):
        return True


@pytest.fixture
def redis(monkeypatch):
    r = FakeRedis()

    async def get():
        return r

    import app.core.redis as core_redis
    monkeypatch.setattr(core_redis, "get_redis", get)
    monkeypatch.setattr(settings, "vision_price_per_mtok", {"gemini-2.5-flash": [0.30, 2.50]})
    return r


@pytest.mark.asyncio
async def test_setup_result_trues_up_flat_charge(client, db_session, redis, monkeypatch):
    monkeypatch.setattr(settings, "setup_run_cost_per_camera_usd", 0.005)
    org = await _org(db_session, "spend")
    site = await _site(db_session, org)
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, site, agent)
    run = SetupRun(org_id=org.id, site_id=site.id, camera_count=1)
    db_session.add(run)
    await db_session.flush()
    db_session.add(CameraSetupProposal(org_id=org.id, site_id=site.id, camera_id=cam.id, run_id=run.id))
    await db_session.flush()

    r = await client.post(f"/api/agents/me/setup-jobs/{cam.id}", headers={"Authorization": f"Bearer {token}"},
                          json={"error": "camera dark", "usage": {
                              "model": "gemini-2.5-flash", "calls": 2, "input_tokens": 10_000, "output_tokens": 400}})
    assert r.status_code == 204, r.text
    row = (await db_session.execute(select(EdgeAIUsage))).scalar_one()
    measured = (10_000 * 0.30 + 400 * 2.50) / 1e6
    assert row.provider == "gemini-setup" and row.calls == 2 and row.cost_usd == pytest.approx(measured)
    org_key = next(k for k in redis.v if str(org.id) in k)
    assert redis.v[org_key] == pytest.approx(measured - 0.005)   # refund of the over-estimate


@pytest.mark.asyncio
async def test_unpriced_model_keeps_the_estimate(db_session, redis):
    org = await _org(db_session, "spend2")
    cam = await _camera(db_session, org, await _site(db_session, org))
    cost = await ai_spend.record_measured(db_session, cam, "gemini-verify", "mystery-model", 100, 10, 0.001)
    assert cost == 0.001 and redis.v == {}
