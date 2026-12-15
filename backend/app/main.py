import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app.config import MISCONFIGURED, settings
from app.core.bus import bus, run_once
from app.core.database import async_session_factory, engine
from app.core.middleware import ImpersonationAuditMiddleware, RequestIDMiddleware, TimingMiddleware
from app.core.rate_limit import RateLimitMiddleware
from app.core.rls import inactive_policies
from app.core.security import hash_password
from app.models.organization import Organization
from app.models.user import User

from app.api.auth import router as auth_router
from app.api.cameras import router as cameras_router
from app.api.events import router as events_router
from app.api.alerts import router as alerts_router
from app.api.sites import router as sites_router
from app.api.internal import router as internal_router
from app.api.admin import router as admin_router
from app.api.settings import router as settings_router
from app.api.test_camera import router as test_camera_router
from app.api.agents import router as agents_router
from app.api.camera_connections import router as camera_connections_router
from app.api.camera_setup import router as camera_setup_router
from app.api.fleet import router as fleet_router
from app.api.digests import router as digests_router
from app.api.chat import router as chat_router
from app.api.assistant import router as assistant_router
from app.api.devices import router as devices_router
from app.api.edge_uploads import router as edge_uploads_router
from app.api.edge_credentials import router as edge_credentials_router
from app.api.webrtc import router as webrtc_router
from app.api.agent_control import router as agent_control_router
from app.api.quick import router as quick_router
from app.ws.events import router as ws_router
from app.api.health import router as health_router
from app.api.metrics import router as metrics_router
from app.api.analytics import router as analytics_router
from app.api.agent_specs import router as agent_specs_router
from app.services.alert_escalation import run_escalation_sweep
from app.services.fleet_health import run_fleet_health_sweep
from app.services.retention import run_retention_sweep
from app.services import action_dispatcher
from app.services.digest.scheduler import (
    APSCHEDULER_AVAILABLE,
    schedule_all,
    start_scheduler,
)

logging.basicConfig(level=logging.INFO if not settings.debug else logging.DEBUG)
logger = logging.getLogger(__name__)


async def _get_or_create_super_org(session) -> Organization:
    """The super admin's own organisation.

    Super admin used to have org_id = NULL, which made every "my org" surface
    (settings, sites, team, digests) return 400 for them — so they could not
    add a camera or create a site to test with. Giving them a real org fixes
    all of those at once and costs nothing elsewhere: org filtering is
    bypassed by ROLE, not by a null org_id.
    """
    slug = "nightwatch-hq"
    existing = (
        await session.execute(select(Organization).where(Organization.slug == slug))
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    org = Organization(name=settings.super_admin_org_name, slug=slug, plan="internal")
    session.add(org)
    await session.flush()
    logger.info(f"Super admin org created: {org.name}")
    return org


async def seed_super_admin():
    async with async_session_factory() as session:
        org = await _get_or_create_super_org(session)

        # Repair EVERY super admin missing an org, not just the configured
        # one. Extra super admins can be created through the admin UI, and one
        # with a null org hits the same broken "my org" surfaces that this
        # change exists to fix.
        orphaned = (
            await session.execute(
                select(User).where(User.role == "super_admin", User.org_id.is_(None))
            )
        ).scalars().all()
        for orphan in orphaned:
            orphan.org_id = org.id
            logger.info(f"Super admin adopted org: {orphan.username} -> {org.name}")
        if orphaned:
            await session.commit()

        result = await session.execute(
            select(User).where(User.username == settings.super_admin_username)
        )
        if result.scalar_one_or_none():
            logger.info(f"Super admin already exists: {settings.super_admin_username}")
            return

        admin = User(
            org_id=org.id,
            username=settings.super_admin_username,
            password_hash=hash_password(settings.super_admin_password),
            name="Super Admin",
            role="super_admin",
        )
        session.add(admin)
        await session.commit()
        logger.info(f"Super admin created: {settings.super_admin_username}")


def _once(name: str, ttl_seconds: int, job):
    """Every instance runs the scheduler; only one runs each tick's sweep."""
    async def run():
        if await run_once(name, ttl_seconds):
            await job()
    run.__name__ = f"once_{name}"
    return run


@asynccontextmanager
async def lifespan(app: FastAPI):
    if MISCONFIGURED:
        # No scheduler, dispatcher or seeding with placeholder secrets.
        yield
        return
    # Startup
    # A failed check only stops startup when REQUIRE_TENANT_RLS is set; a DB
    # blip during a cold start must not take the API down otherwise.
    try:
        async with async_session_factory() as session:
            inactive = await inactive_policies(session)
    except Exception:
        if settings.require_tenant_rls:
            raise
        logger.exception("Tenant RLS check failed at startup")
        inactive = []
    if inactive:
        message = f"Tenant RLS inactive on {len(inactive)} tables. Check migrations and use a non-BYPASSRLS runtime role."
        if settings.require_tenant_rls:
            raise RuntimeError(message)
        logger.warning(message)
    try:
        await seed_super_admin()
    except Exception:
        logger.exception("seed_super_admin failed — continuing startup")

    # Cross-instance pub/sub: dashboard broadcasts and edge-box control
    # requests reach whichever instance holds the socket.
    await bus.start()

    scheduler = None
    if APSCHEDULER_AVAILABLE:
        try:
            scheduler = start_scheduler()
            if scheduler is not None:
                await schedule_all(scheduler)
                app.state.digest_scheduler = scheduler
                # Escalation sweep. One minute is the resolution of the whole
                # ladder — rung delays are in seconds but nothing escalates
                # faster than the sweep runs, so sub-minute rungs would be a
                # promise the scheduler cannot keep.
                scheduler.add_job(
                    _once("escalation_sweep", 50, run_escalation_sweep),
                    "interval",
                    minutes=1,
                    id="alert_escalation_sweep",
                    max_instances=1,       # never overlap with a slow previous run
                    coalesce=True,         # a missed window runs once, not N times
                )
                # Fleet health / failover. Every minute so a dead appliance
                # is noticed promptly; the 5-minute staleness threshold inside
                # the sweep — not this interval — is what prevents flapping.
                scheduler.add_job(
                    _once("fleet_health_sweep", 50, run_fleet_health_sweep),
                    "interval",
                    minutes=1,
                    id="fleet_health_sweep",
                    max_instances=1,
                    coalesce=True,
                )
                # Retention purge. Daily and off-peak: it deletes media and
                # rows, so it should not compete with the evening digest run
                # or with normal daytime traffic.
                scheduler.add_job(
                    _once("retention_sweep", 3600, run_retention_sweep),
                    "cron",
                    hour=3,
                    minute=30,
                    id="event_retention_sweep",
                    max_instances=1,
                    coalesce=True,
                )
        except Exception:
            logger.exception("Failed to initialise digest scheduler")
    else:
        logger.warning("APScheduler not installed; scheduled digests disabled")
    action_stop = asyncio.Event()
    action_task = None
    if settings.action_worker_enabled:
        action_task = asyncio.create_task(action_dispatcher.run_forever(action_stop))
    logger.info("Nightwatch API started")
    yield
    action_stop.set()
    if action_task is not None:
        try:
            await asyncio.wait_for(action_task, timeout=5)
        except Exception:
            action_task.cancel()
    # Shutdown
    await bus.stop()
    if scheduler is not None:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            logger.exception("Error shutting down digest scheduler")
    try:
        await engine.dispose()
    except Exception:
        pass


app = FastAPI(
    title="Nightwatch API",
    description="AI CCTV Event Intelligence Platform",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Pydantic errors may include a submitted password, token or full request body.
    return JSONResponse(status_code=422, content={
        "detail": [
            {"loc": list(error["loc"]), "type": error["type"], "msg": "Invalid request value"}
            for error in exc.errors()
        ]
    })


class MisconfiguredGuard:
    """Refuse every route but the health checks while secrets are unset.

    Innermost, so CORS still wraps the 503 and the dashboard can show it.
    """

    ALLOWED = {"/health", "/healthz", "/readyz"}

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if MISCONFIGURED and scope["type"] in ("http", "websocket") and scope["path"] not in self.ALLOWED:
            detail = (
                "Server misconfigured: set " + ", ".join(MISCONFIGURED)
                + " on the backend to random values of at least 16 characters, then redeploy."
            )
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1011})
                return
            await JSONResponse(status_code=503, content={"detail": detail})(scope, receive, send)
            return
        await self.app(scope, receive, send)


if MISCONFIGURED:
    logger.error("Refusing to serve: placeholder or short secrets: %s", ", ".join(MISCONFIGURED))

# Middleware — order matters: last added = outermost (first to handle request/response).
# CORSMiddleware must be outermost so CORS headers are present on ALL responses,
# including errors thrown by inner middleware (rate limiter, etc.).
app.add_middleware(MisconfiguredGuard)
app.add_middleware(TimingMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(ImpersonationAuditMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.browser_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(auth_router)
app.include_router(cameras_router)
app.include_router(events_router)
app.include_router(alerts_router)
app.include_router(sites_router)
app.include_router(internal_router)
app.include_router(admin_router)
app.include_router(settings_router)
app.include_router(test_camera_router)
app.include_router(agents_router)
app.include_router(fleet_router)
app.include_router(camera_connections_router)
app.include_router(camera_setup_router)
app.include_router(digests_router)
app.include_router(chat_router)
app.include_router(assistant_router)
app.include_router(devices_router)
app.include_router(edge_uploads_router)
app.include_router(edge_credentials_router)
app.include_router(webrtc_router)
app.include_router(agent_control_router)
app.include_router(quick_router)
app.include_router(ws_router)
app.include_router(health_router)
app.include_router(metrics_router)
app.include_router(analytics_router)
app.include_router(agent_specs_router)
