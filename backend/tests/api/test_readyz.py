from sqlalchemy import text

from app.api.health import expected_heads


async def test_health_is_dependency_free(client):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


async def test_readyz_not_ready_without_migrations(client):
    # The test schema comes from create_all: there is no alembic_version table,
    # which is exactly what a deploy that skipped `alembic upgrade head` looks like.
    resp = await client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["redis"] == "ok"
    assert "://" not in body["checks"]["database"]  # no connection string leaked


async def test_readyz_wrong_revision(client, db_session):
    await db_session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
    await db_session.execute(text("INSERT INTO alembic_version VALUES ('0000old')"))
    await db_session.commit()
    resp = await client.get("/readyz")
    assert resp.status_code == 503
    assert "0000old" in resp.json()["checks"]["database"]
    await db_session.execute(text("DROP TABLE alembic_version"))
    await db_session.commit()


async def test_readyz_ready_at_head(client, db_session):
    (head,) = expected_heads()
    await db_session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
    await db_session.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": head})
    await db_session.commit()
    try:
        resp = await client.get("/readyz")
        assert resp.status_code == 200, resp.json()
        assert resp.json() == {"status": "ready", "checks": {"database": "ok", "redis": "ok", "config": "ok"}}
    finally:
        await db_session.execute(text("DROP TABLE alembic_version"))
        await db_session.commit()


def test_single_migration_head():
    # Two heads means two branches of migrations nobody merged; deploys would
    # stop at one of them.
    assert len(expected_heads()) == 1
