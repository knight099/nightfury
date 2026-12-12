"""Edge versioning: backend answers N and N-1, 426 for anything else."""
import pytest
from sqlalchemy import func, select

from app.core import edge_protocol
from app.models.event import Event
from tests.api.test_security_fixes import _agent, _camera, _event_body, _org, _site


async def _setup(db_session):
    org = await _org(db_session, "A")
    agent, token = await _agent(db_session, org)
    cam = await _camera(db_session, org, await _site(db_session, org), agent)
    return cam, token


@pytest.mark.parametrize("header,ok", [(None, True), ("0", True), ("1", True), ("2", False), ("x", False)])
async def test_protocol_header_range(client, db_session, header, ok):
    cam, token = await _setup(db_session)
    headers = {"Authorization": f"Bearer {token}"}
    if header is not None:
        headers[edge_protocol.HEADER] = header
    resp = await client.post("/internal/events", json=_event_body(cam.id), headers=headers)
    assert resp.status_code == (201 if ok else 426), resp.text


async def test_device_token_endpoints_check_protocol(client, db_session):
    _, token = await _setup(db_session)
    resp = await client.post(
        "/api/edge/upload-url",
        json={"path": "x", "content_type": "image/webp"},
        headers={"Authorization": f"Bearer {token}", edge_protocol.HEADER: "99"},
    )
    assert resp.status_code == 426


@pytest.mark.parametrize("version,status", [(0, 201), (1, 201), (2, 426)])
async def test_event_schema_version(client, db_session, version, status):
    cam, token = await _setup(db_session)
    resp = await client.post(
        "/internal/events",
        json={**_event_body(cam.id), "schema_version": version},
        headers={"Authorization": f"Bearer {token}", edge_protocol.HEADER: "1"},
    )
    assert resp.status_code == status
    stored = (await db_session.execute(select(func.count()).select_from(Event))).scalar()
    assert stored == (1 if status == 201 else 0)


async def test_rule_carries_schema_version(auth_client):
    resp = await auth_client.post("/api/alerts/rules", json={
        "name": "r", "event_types": ["person"], "notify_channels": ["email"],
        "notify_contacts": [{"type": "email", "value": "a@example.com"}],
    })
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["schema_version"] == edge_protocol.RULE_SCHEMA_VERSION
