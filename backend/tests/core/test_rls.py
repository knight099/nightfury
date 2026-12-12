"""Row-level security hides other orgs' rows even when a query forgets its filter."""
import uuid

import pytest
from sqlalchemy import select, text

from app.core.rls import ORG_TABLES, apply_tenant_scope, enable_statements
from app.models.camera import Camera
from app.models.organization import Organization
from app.models.site import Site
from app.models.user import User

ROLE = "nw_rls_probe"


async def _enable(db):
    for stmt in enable_statements():
        await db.execute(text(stmt))
    await db.execute(text(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') "
                          f"THEN CREATE ROLE {ROLE} NOLOGIN; END IF; END $$"))
    await db.execute(text(f"GRANT SELECT, INSERT ON {', '.join(ORG_TABLES)} TO {ROLE}"))


async def _org_with_camera(db, name):
    org = Organization(name=name, slug=f"{name}-{uuid.uuid4().hex[:6]}")
    db.add(org)
    await db.flush()
    sites = [Site(org_id=org.id, name=f"{name}-a"), Site(org_id=org.id, name=f"{name}-b")]
    db.add_all(sites)
    await db.flush()
    for s in sites:
        db.add(Camera(org_id=org.id, site_id=s.id, name=f"{s.name}-cam", ingest_mode="rtsp_pull",
                      rtsp_url="rtsp://10.0.0.1/x"))
    await db.flush()
    return org, sites


def _user(org, role="owner", sites=None):
    return User(org_id=org.id if org else None, username="u", password_hash="x", name="u",
                role=role, sites_access=sites or [])


@pytest.mark.asyncio
async def test_rls_scopes_unfiltered_queries_to_caller(db_session):
    a, a_sites = await _org_with_camera(db_session, "alpha")
    b, _ = await _org_with_camera(db_session, "beta")
    await _enable(db_session)
    await db_session.execute(text(f"SET LOCAL ROLE {ROLE}"))

    # Unset scope (scheduler, /internal): every row.
    assert len((await db_session.execute(select(Camera.id))).all()) == 4

    await apply_tenant_scope(db_session, _user(a))
    orgs = {r for (r,) in (await db_session.execute(select(Camera.org_id))).all()}
    assert orgs == {a.id}

    # Writing into another org is refused by WITH CHECK.
    with pytest.raises(Exception):
        async with db_session.begin_nested():
            db_session.add(Site(org_id=b.id, name="smuggled"))
            await db_session.flush()

    await apply_tenant_scope(db_session, _user(a, sites=[a_sites[0].id]))
    rows = (await db_session.execute(select(Camera.site_id))).all()
    assert [r for (r,) in rows] == [a_sites[0].id]

    await apply_tenant_scope(db_session, _user(None, role="super_admin"))
    await db_session.execute(text("SELECT set_config('app.org_id', '', true)"))
    await db_session.execute(text("SELECT set_config('app.site_ids', '', true)"))
    assert len((await db_session.execute(select(Camera.id))).all()) == 4

    await db_session.execute(text("RESET ROLE"))


@pytest.mark.asyncio
async def test_scope_survives_a_mid_request_commit(db_session, test_org):
    await apply_tenant_scope(db_session, _user(test_org))
    await db_session.commit()
    got = (await db_session.execute(text("SELECT current_setting('app.org_id', true)"))).scalar()
    assert got == str(test_org.id)


async def test_runtime_policy_check(db_session):
    from app.core.rls import inactive_policies

    assert await inactive_policies(db_session)
    await _enable(db_session)
    await db_session.execute(text(f"SET LOCAL ROLE {ROLE}"))
    assert await inactive_policies(db_session) == []


async def test_rls_covers_users_agents_and_audit_log(db_session):
    from app.core.rls import ADMIN_ONLY_TABLES
    from app.models.agent import Agent
    from app.models.audit_log import AuditLog

    a, _ = await _org_with_camera(db_session, "gamma")
    b, _ = await _org_with_camera(db_session, "delta")
    for org in (a, b):
        db_session.add(User(org_id=org.id, username=f"u-{org.slug}", password_hash="x", name="u", role="owner"))
        db_session.add(Agent(org_id=org.id, machine_id=f"m-{org.slug}", pubkey="pk", device_token_hash="x"))
    db_session.add(User(org_id=None, username=f"root-{uuid.uuid4().hex[:6]}", password_hash="x", name="r",
                        role="super_admin"))
    db_session.add(AuditLog(actor_user_id=uuid.uuid4(), actor_username="root", method="POST", path="/x",
                            status_code=200))
    await db_session.flush()
    await _enable(db_session)
    await db_session.execute(text(f"GRANT SELECT, INSERT ON {', '.join(ADMIN_ONLY_TABLES)} TO {ROLE}"))
    await db_session.execute(text(f"SET LOCAL ROLE {ROLE}"))

    await apply_tenant_scope(db_session, _user(a))
    assert {o for (o,) in (await db_session.execute(select(User.org_id))).all()} == {a.id}
    assert {o for (o,) in (await db_session.execute(select(Agent.org_id))).all()} == {a.id}
    assert (await db_session.execute(select(AuditLog.id))).all() == []
    with pytest.raises(Exception):
        async with db_session.begin_nested():
            db_session.add(AuditLog(actor_user_id=uuid.uuid4(), actor_username="x", method="GET",
                                    path="/y", status_code=200))
            await db_session.flush()
    await db_session.execute(text("RESET ROLE"))
