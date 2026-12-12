"""scripts.place_unplaced places orphaned cameras and reports the rest."""
from contextlib import asynccontextmanager

import pytest

from scripts import place_unplaced
from tests.api.test_security_fixes import _agent, _camera, _org, _site


@pytest.mark.asyncio
async def test_places_cameras_with_a_box_and_reports_the_rest(db_session, capsys):
    org = await _org(db_session, "placer")
    site = await _site(db_session, org)
    agent, _ = await _agent(db_session, org)
    agent.site_id = site.id
    agent.status = "online"
    orphan = await _camera(db_session, org, site)            # box at its site: gets placed
    lonely_site = await _site(db_session, org)
    stuck = await _camera(db_session, org, lonely_site)      # no box at its site
    await db_session.flush()

    @asynccontextmanager
    async def factory():
        yield db_session

    left = await place_unplaced.run(session_factory=factory)
    await db_session.refresh(orphan)
    await db_session.refresh(stuck)
    assert orphan.agent_id == agent.id and stuck.agent_id is None
    assert left == {org.id: 1}
    assert "1 placed, 1 still unplaced" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_dry_run_changes_nothing(db_session):
    org = await _org(db_session, "placer-dry")
    site = await _site(db_session, org)
    cam = await _camera(db_session, org, site)

    @asynccontextmanager
    async def factory():
        yield db_session

    assert await place_unplaced.run(dry_run=True, session_factory=factory) == {org.id: 1}
    assert cam.agent_id is None
