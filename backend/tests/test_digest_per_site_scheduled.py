"""Scheduled digests are also generated per site for multi-site orgs."""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.organization import Organization
from app.models.site import Site
from app.services.digest.scheduler import _site_ids_for_digest
from app.services.digest.service import DigestService


async def _org(db, sites):
    org = Organization(name="Acme", slug=f"acme-{uuid.uuid4().hex[:6]}", whatsapp_number="919876543210")
    db.add(org)
    await db.flush()
    rows = [Site(org_id=org.id, name=f"S{i}") for i in range(sites)]
    db.add_all(rows)
    await db.flush()
    return org, rows


@pytest.mark.asyncio
async def test_single_site_org_gets_no_extra_site_digests(db_session):
    org, _ = await _org(db_session, 1)
    assert await _site_ids_for_digest(db_session, org.id) == []


@pytest.mark.asyncio
async def test_multi_site_org_gets_one_per_site(db_session):
    org, sites = await _org(db_session, 3)
    assert set(await _site_ids_for_digest(db_session, org.id)) == {s.id for s in sites}


def _svc(db):
    spend = MagicMock()
    spend.try_charge = AsyncMock(return_value=True)
    notif = MagicMock()
    notif.send_text_whatsapp = AsyncMock(return_value=True)
    return DigestService(db=db, gemini=MagicMock(), spend_tracker=spend,
                         notification=notif, dashboard_base_url="https://app"), notif


@pytest.mark.asyncio
async def test_scheduled_site_digest_is_dashboard_only(db_session):
    org, sites = await _org(db_session, 2)
    svc, notif = _svc(db_session)
    end = datetime.now(timezone.utc)
    d = await svc.generate(org_id=org.id, kind="scheduled_morning", start=end - timedelta(hours=8),
                           end=end, site_id=sites[0].id)
    assert d.site_id == sites[0].id
    assert d.delivered_channels == ["dashboard"]
    notif.send_text_whatsapp.assert_not_called()


@pytest.mark.asyncio
async def test_org_wide_scheduled_digest_still_messages(db_session):
    org, _ = await _org(db_session, 2)
    svc, notif = _svc(db_session)
    end = datetime.now(timezone.utc)
    d = await svc.generate(org_id=org.id, kind="scheduled_morning", start=end - timedelta(hours=8), end=end)
    assert "whatsapp" in d.delivered_channels
