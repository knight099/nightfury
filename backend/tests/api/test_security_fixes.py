"""Regression tests for the 2026-12-12 gap-review security fixes."""
import hashlib
import hmac
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from app.config import Settings, settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.egress import UnsafeURLError, assert_public_url, check_url_syntax
from app.main import app
from app.models.agent import Agent
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.device_provision import DeviceProvision
from app.models.event import Event
from app.models.organization import Organization
from app.models.site import Site
from app.models.user import User
from app.services.device_token_service import DeviceTokenService


# ---------------------------------------------------------------- helpers


async def _org(db, name):
    org = Organization(name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:6]}")
    db.add(org)
    await db.flush()
    return org


async def _site(db, org, name="HQ"):
    site = Site(org_id=org.id, name=name, timezone="Asia/Kolkata")
    db.add(site)
    await db.flush()
    return site


async def _camera(db, org, site, agent=None):
    cam = Camera(
        org_id=org.id,
        site_id=site.id,
        name=f"cam-{uuid.uuid4().hex[:4]}",
        ingest_mode="rtsp_pull",
        rtsp_url="rtsp://10.0.0.5/stream1",
        agent_id=agent.id if agent else None,
    )
    db.add(cam)
    await db.flush()
    return cam


async def _agent(db, org):
    token, hashed, token_id = DeviceTokenService.mint()
    agent = Agent(
        org_id=org.id,
        machine_id=f"machine-{uuid.uuid4().hex[:8]}",
        pubkey="pk",
        device_token_hash=hashed,
        device_token_id=token_id,
        status="online",
    )
    db.add(agent)
    await db.flush()
    return agent, token


def _event_body(camera_id):
    return {
        "camera_id": str(camera_id),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": "person",
        "confidence": 0.9,
        "severity": "high",
        "description": "person at door",
        "snapshot_url": "gs://bucket/snap.jpg",
    }


# ------------------------------------------- internal endpoints: tenant scope


@pytest.mark.asyncio
async def test_agent_cannot_ingest_event_for_other_org_camera(client, db_session):
    org_a = await _org(db_session, "A")
    org_b = await _org(db_session, "B")
    cam_b = await _camera(db_session, org_b, await _site(db_session, org_b))
    _, token_a = await _agent(db_session, org_a)

    resp = await client.post(
        "/internal/events",
        json=_event_body(cam_b.id),
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert resp.status_code == 404
    rows = (await db_session.execute(Event.__table__.select())).all()
    assert rows == []


@pytest.mark.asyncio
async def test_agent_can_ingest_event_for_own_org_camera(client, db_session):
    org = await _org(db_session, "A")
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, await _site(db_session, org), agent)

    resp = await client.post(
        "/internal/events",
        json=_event_body(cam.id),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_heartbeat_cannot_touch_foreign_or_unplaced_cameras(client, db_session):
    org_a = await _org(db_session, "A")
    org_b = await _org(db_session, "B")
    site_a = await _site(db_session, org_a)
    agent_a, token_a = await _agent(db_session, org_a)
    other_agent_a, _ = await _agent(db_session, org_a)
    own = await _camera(db_session, org_a, site_a, agent_a)
    sibling = await _camera(db_session, org_a, site_a, other_agent_a)
    foreign = await _camera(db_session, org_b, await _site(db_session, org_b))
    for cam in (own, sibling, foreign):
        cam.status = "offline"
    await db_session.flush()

    resp = await client.post(
        "/internal/heartbeat",
        json={
            "worker_id": "box-a",
            "cameras": [
                {"camera_id": str(c.id), "status": "online", "frames_processed": 5}
                for c in (own, sibling, foreign)
            ],
        },
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert resp.status_code == 200
    for cam in (own, sibling, foreign):
        await db_session.refresh(cam)
    assert own.status == "online"
    assert sibling.status == "offline"
    assert foreign.status == "offline"
    assert foreign.last_frame_at is None


# ----------------------------------------------------- placeholder secrets


def test_settings_refuse_placeholder_secrets_outside_debug():
    with pytest.raises(ValueError, match="WORKER_API_KEY"):
        Settings(
            debug=False,
            secret_key="x" * 32,
            worker_api_key="change-me-worker-secret",
            stream_token_secret="y" * 32,
        )


def test_settings_allow_placeholders_in_debug():
    s = Settings(debug=True, secret_key="change-me", worker_api_key="change-me", stream_token_secret="change-me")
    assert s.debug is True


# ------------------------------------------------------ alerts site scoping


@pytest.fixture
def as_user(db_session):
    clients = []

    async def make(user):
        async def override_get_db():
            yield db_session

        async def override_user():
            return user

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = override_user
        c = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        clients.append(c)
        return c

    yield make
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_site_restricted_user_sees_only_own_site_rules(db_session, as_user):
    org = await _org(db_session, "A")
    site_1 = await _site(db_session, org, "One")
    site_2 = await _site(db_session, org, "Two")
    common = dict(
        org_id=org.id, event_types=["person"], notify_channels=["email"],
        notify_contacts=[{"type": "email", "value": "a@example.com"}],
    )
    db_session.add_all([
        AlertRule(name="mine", site_id=site_1.id, **common),
        AlertRule(name="theirs", site_id=site_2.id, **common),
        AlertRule(name="org-wide", site_id=None, **common),
    ])
    user = User(
        org_id=org.id, username=f"u-{uuid.uuid4().hex[:6]}", password_hash="x",
        name="Site One Admin", role="admin", sites_access=[site_1.id],
    )
    db_session.add(user)
    await db_session.flush()

    c = await as_user(user)
    resp = await c.get("/api/alerts/rules")
    assert resp.status_code == 200
    assert [r["name"] for r in resp.json()] == ["mine"]

    # Can't create a rule for a site or camera outside their scope.
    cam_2 = await _camera(db_session, org, site_2)
    payload = dict(name="x", notify_channels=["email"],
                   notify_contacts=[{"type": "email", "value": "a@example.com"}])
    assert (await c.post("/api/alerts/rules", json={**payload, "site_id": str(site_2.id)})).status_code == 404
    assert (await c.post("/api/alerts/rules", json=payload)).status_code == 403
    assert (await c.post("/api/alerts/rules", json={
        **payload, "site_id": str(site_1.id), "cameras": [str(cam_2.id)],
    })).status_code == 404
    assert (await c.post("/api/alerts/rules", json={**payload, "site_id": str(site_1.id)})).status_code == 201
    await c.aclose()


@pytest.mark.asyncio
async def test_rule_cannot_reference_other_org_camera(auth_client, db_session, test_org):
    other = await _org(db_session, "Other")
    foreign_cam = await _camera(db_session, other, await _site(db_session, other))
    resp = await auth_client.post("/api/alerts/rules", json={
        "name": "x", "cameras": [str(foreign_cam.id)], "notify_channels": ["email"],
        "notify_contacts": [{"type": "email", "value": "a@example.com"}],
    })
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_rule_rejects_internal_webhook_url(auth_client):
    resp = await auth_client.post("/api/alerts/rules", json={
        "name": "x", "notify_channels": ["webhook"], "notify_contacts": [],
        "webhook_url": "http://169.254.169.254/latest/meta-data/",
    })
    assert resp.status_code == 400


# ------------------------------------------------------- rate limit client IP


def _request(xff=None, peer="10.9.9.9"):
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


def test_client_ip_ignores_spoofed_left_entries(monkeypatch):
    from app.core import rate_limit

    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    assert rate_limit._client_ip(_request("1.1.1.1, 2.2.2.2, 203.0.113.7")) == "203.0.113.7"
    monkeypatch.setattr(settings, "trusted_proxy_hops", 0)
    assert rate_limit._client_ip(_request("1.1.1.1")) == "10.9.9.9"


@pytest.mark.asyncio
async def test_login_fails_closed_when_redis_down(client, monkeypatch):
    from app.core import rate_limit

    async def broken():
        raise ConnectionError("redis down")

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(rate_limit, "get_redis", broken)
    resp = await client.post("/api/auth/login", json={"username": "x", "password": "y"})
    assert resp.status_code == 503


# ------------------------------------------------------ device token one-shot


@pytest.mark.asyncio
async def test_device_status_returns_token_only_once(client, db_session, test_org):
    prov = DeviceProvision(
        device_id=uuid.uuid4(),
        code="123456",
        pubkey="pk",
        machine_id="m-1",
        status="claimed",
        device_token="plaintext-token",
        org_id=test_org.id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db_session.add(prov)
    await db_session.flush()

    first = await client.get(f"/api/devices/{prov.device_id}/status")
    assert first.status_code == 200
    assert first.json()["device_token"] == "plaintext-token"

    second = await client.get(f"/api/devices/{prov.device_id}/status")
    assert second.json()["status"] == "delivered"
    assert second.json().get("device_token") is None
    await db_session.refresh(prov)
    assert prov.device_token is None


# ---------------------------------------------------------- webhook egress


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/hook",
    "http://10.0.0.1/hook",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/hook",
    "ftp://example.com/hook",
    "http://user:pass@example.com/hook",
])
def test_check_url_syntax_rejects(url):
    with pytest.raises(UnsafeURLError):
        check_url_syntax(url)


@pytest.mark.asyncio
async def test_assert_public_url_rejects_hostname_resolving_private():
    with pytest.raises(UnsafeURLError):
        await assert_public_url("http://localhost/hook")


@pytest.mark.asyncio
async def test_webhook_signed_with_rule_secret(monkeypatch):
    from app.services import notification_service as ns

    sent = {}

    async def fake_assert(url):
        return None

    class FakeResp:
        status_code = 200

    async def fake_post(url, content, headers, follow_redirects):
        sent.update(url=url, content=content, headers=headers, follow=follow_redirects)
        return FakeResp()

    monkeypatch.setattr(ns, "assert_public_url", fake_assert)
    svc = ns.NotificationService()
    monkeypatch.setattr(svc.http_client, "post", fake_post)

    event = SimpleNamespace(
        id=uuid.uuid4(), event_type="person", severity="high", confidence=0.9,
        description="d", camera_id=uuid.uuid4(), site_id=uuid.uuid4(),
        timestamp=datetime.now(timezone.utc), snapshot_url="s", clip_url=None,
    )
    rule = SimpleNamespace(id=uuid.uuid4(), webhook_secret="rule-secret")
    assert await svc._send_webhook("https://hooks.example.com/x", event, rule) is True

    ts = sent["headers"]["X-Nightwatch-Timestamp"]
    expected = hmac.new(b"rule-secret", f"{ts}.{sent['content']}".encode(), hashlib.sha256).hexdigest()
    assert sent["headers"]["X-Nightwatch-Signature"] == expected
    assert sent["follow"] is False


def test_missing_secrets_boot_misconfigured_not_crash():
    """A deploy without its secrets must boot, answer health, and refuse the rest by name."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    code = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "with TestClient(app) as c:\n"
        "    print(c.get('/healthz').status_code)\n"
        "    r = c.post('/api/auth/login', json={'username': 'a', 'password': 'b'})\n"
        "    print(r.status_code, r.json()['detail'])\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("SECRET_KEY", "WORKER_API_KEY", "STREAM_TOKEN_SECRET", "DEBUG")}
    env["STREAM_TOKEN_SECRET"] = "short"
    env["SECRET_KEY"] = "z" * 32
    env["WORKER_API_KEY"] = "w" * 32
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2], env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    lines = out.stdout.strip().splitlines()
    assert lines[-2] == "200"
    assert lines[-1].startswith("503 Server misconfigured: set STREAM_TOKEN_SECRET")
    assert "SECRET_KEY," not in lines[-1]
