"""Changes an edge box must act on bump its assignments ETag.

Without the bump the box keeps getting 304 from /internal/assignments, so a
camera added in the wizard is never analysed and never offered for live view.
"""
import pytest

from app.core.dependencies import get_agent_from_token
from app.main import app
from app.models.agent import Agent
from app.models.site import Site


async def _agent(db, org):
    site = Site(org_id=org.id, name="Main")
    agent = Agent(org_id=org.id, machine_id="m-etag", pubkey="pk", device_token_hash="x", status="online")
    db.add_all([site, agent])
    await db.flush()
    return site, agent


@pytest.mark.asyncio
async def test_wizard_camera_and_resolved_url_bump_assignment_version(auth_client, db_session, test_org):
    site, agent = await _agent(db_session, test_org)
    v0 = agent.assignment_version

    resp = await auth_client.post(f"/api/agents/{agent.id}/cameras", json={
        "name": "Gate", "site_id": str(site.id), "onvif_xaddr": "http://192.168.1.20/onvif/device_service",
        "user": "admin", "password": "pw",
    })
    assert resp.status_code == 201, resp.text
    cam_id = resp.json()["camera_id"]
    await db_session.refresh(agent)
    v1 = agent.assignment_version
    assert v1 > v0

    app.dependency_overrides[get_agent_from_token] = lambda: agent
    try:
        r = await auth_client.post(f"/api/agents/me/resolve-jobs/{cam_id}",
                                   json={"rtsp_url": "rtsp://192.168.1.20:554/ch1"})
    finally:
        app.dependency_overrides.pop(get_agent_from_token, None)
    assert r.status_code == 204, r.text
    await db_session.refresh(agent)
    assert agent.assignment_version > v1
