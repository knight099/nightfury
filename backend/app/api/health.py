"""Liveness and readiness.

/health and /healthz answer "is the process up" and never touch a dependency,
so a slow database does not get a healthy container restarted.

/readyz answers "can this instance serve traffic": the database answers, Redis
answers, and the database schema is at the migration head this code was built
for. A deploy that skipped `alembic upgrade head` shows up here as 503 instead
of as 500s on whichever endpoint first touches a new column.
"""
import asyncio
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.core.redis import get_redis

router = APIRouter(tags=["health"])

CHECK_TIMEOUT_SECONDS = 3.0
_BACKEND_DIR = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def expected_heads() -> frozenset[str]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "alembic"))
    return frozenset(ScriptDirectory.from_config(cfg).get_heads())


async def _check_db(session: AsyncSession) -> tuple[bool, str]:
    rows = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
    current = frozenset(rows)
    if current != expected_heads():
        return False, f"schema at {sorted(current)}, code expects {sorted(expected_heads())}"
    return True, "ok"


async def _check_redis() -> tuple[bool, str]:
    redis = await get_redis()
    await redis.ping()
    return True, "ok"


async def _run(check) -> tuple[bool, str]:
    try:
        return await asyncio.wait_for(check, CHECK_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        return False, "timeout"
    except Exception as e:  # never leak connection strings: class name only
        return False, type(e).__name__


@router.get("/health")
@router.get("/healthz")
async def health():
    return {"status": "ok", "service": settings.app_name}


@router.get("/readyz")
async def readyz(db: AsyncSession = Depends(get_db, scope="function")):
    (db_ok, db_msg), (redis_ok, redis_msg) = await asyncio.gather(
        _run(_check_db(db)), _run(_check_redis())
    )
    if not db_ok:
        try:  # leave get_db nothing to commit on a failed transaction
            await db.rollback()
        except Exception:
            pass
    from app.config import MISCONFIGURED

    config_msg = ("unset: " + ", ".join(MISCONFIGURED)) if MISCONFIGURED else "ok"
    ready = db_ok and redis_ok and not MISCONFIGURED
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "ready" if ready else "not_ready",
            "checks": {"database": db_msg, "redis": redis_msg, "config": config_msg},
        },
    )
