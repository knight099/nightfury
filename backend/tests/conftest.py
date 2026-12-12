import asyncio
import os

# Real-looking secrets so Settings' placeholder guard passes without DEBUG
# (DEBUG would turn on SQL echo for the whole suite).
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef")
os.environ.setdefault("WORKER_API_KEY", "test-worker-key-0123456789abcdef")
os.environ.setdefault("STREAM_TOKEN_SECRET", "test-stream-secret-0123456789ab")
# Tests drive the dispatcher directly; no background delivery against the dev DB.
os.environ.setdefault("ACTION_WORKER_ENABLED", "false")
import uuid
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.security import hash_password
from app.main import app
from app.models.base import Base
from app.models.organization import Organization
from app.models.user import User

def _resolve_test_db_url() -> str:
    """Require an explicit, dedicated test database — never fall back to
    settings.database_url. This fixture file runs create_all/drop_all
    around every single test; pointed at the real database (e.g. because
    a .env got copied into a new environment without a distinct
    TEST_DATABASE_URL) this drops every application table with no way
    back short of a database-level restore.

    2026-08-01 incident: exactly this happened — TEST_DB_URL was
    `settings.database_url` with no guard, a copied .env pointed both at
    the same real Postgres instance, and the test suite's teardown
    dropped every table in it.
    """
    url = settings.test_database_url
    if not url:
        raise RuntimeError(
            "TEST_DATABASE_URL is not set. The test suite must never run against "
            "settings.database_url (the real database) — set TEST_DATABASE_URL in "
            "your .env to a separate, disposable database before running tests."
        )
    if url == settings.database_url:
        raise RuntimeError(
            "TEST_DATABASE_URL is identical to DATABASE_URL. Refusing to run "
            "destructive create_all/drop_all against what may be the real database — "
            "point TEST_DATABASE_URL at a separate, disposable database."
        )
    return url


TEST_DB_URL = _resolve_test_db_url()


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(autouse=True)
def _disable_rate_limit():
    """Rate-limit windows accumulate in shared Redis across test runs and
    produce flaky 429s. Disable globally for tests; dedicated rate-limit
    tests opt back in explicitly."""
    from app.config import settings as _s
    prev = _s.rate_limit_enabled
    _s.rate_limit_enabled = False
    yield
    _s.rate_limit_enabled = prev


@pytest_asyncio.fixture(autouse=True)
async def _reset_redis_pool():
    """Recreate the module-level redis pool per-test.

    The application caches a `redis.ConnectionPool` at import time. Because each
    pytest-asyncio test runs on a fresh event loop, connections opened against
    the pool in one test become unusable in the next. Recreating the pool per
    test keeps every test isolated.
    """
    from app.core import redis as redis_module

    # The pool lives in app.core.redis._redis_pool and is created lazily by
    # _get_pool(); clearing it makes this test build a pool on its own loop.
    redis_module._redis_pool = None
    yield
    pool = redis_module._redis_pool
    redis_module._redis_pool = None
    if pool is not None:
        try:
            await pool.disconnect(inuse_connections=True)
        except Exception:
            pass


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def test_org(db_session: AsyncSession) -> Organization:
    org = Organization(name="Test Org", slug=f"test-org-{uuid.uuid4().hex[:6]}")
    db_session.add(org)
    await db_session.flush()
    return org


@pytest_asyncio.fixture
async def test_user(db_session: AsyncSession, test_org: Organization) -> User:
    user = User(
        org_id=test_org.id,
        username=f"user-{uuid.uuid4().hex[:6]}",
        password_hash=hash_password("testpass"),
        name="Test User",
        role="owner",
    )
    db_session.add(user)
    await db_session.flush()
    return user


@pytest_asyncio.fixture
async def super_admin(db_session: AsyncSession) -> User:
    admin = User(
        org_id=None,
        username=f"admin-{uuid.uuid4().hex[:6]}",
        password_hash=hash_password("testpass"),
        name="Test Admin",
        role="super_admin",
    )
    db_session.add(admin)
    await db_session.flush()
    return admin


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def auth_client(
    db_session: AsyncSession, test_user: User
) -> AsyncGenerator[AsyncClient, None]:
    """Client authenticated as a regular org owner via dependency override."""

    async def override_get_db():
        yield db_session

    async def override_get_current_user():
        return test_user

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def admin_client(
    db_session: AsyncSession, super_admin: User
) -> AsyncGenerator[AsyncClient, None]:
    """Client authenticated as super_admin via dependency override."""

    async def override_get_db():
        yield db_session

    async def override_get_current_user():
        return super_admin

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = override_get_current_user

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c

    app.dependency_overrides.clear()
