"""The main chat as controller: tools, proposal kinds and guardrails."""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.models.agent import Agent
from app.models.alert_rule import AlertRule
from app.models.camera import Camera
from app.models.camera_connection import CameraConnection
from app.models.device_provision import DeviceProvision
from app.models.site import Site
from app.services.assistant import guardrails, loop, registry
from app.services.assistant.proposals import create_proposal
from app.services.assistant.tools import control


async def _estate(db, org_id):
    site = Site(org_id=org_id, name="Warehouse", timezone="UTC")
    db.add(site)
    await db.flush()
    cams = [
        Camera(org_id=org_id, site_id=site.id, name=n, ingest_mode="rtsp_pull",
               rtsp_url=f"rtsp://10.0.0.{i}/s")
        for i, n in enumerate(["Gate", "Yard", "Dock"], start=2)
    ]
    db.add_all(cams)
    await db.flush()
    return site, cams


def _ctx(db, user):
    return registry.ToolContext(db, user, user.org_id, uuid.uuid4())


async def _apply(client, prop):
    return await client.post(f"/api/assistant/proposals/{prop['proposal_id']}/apply")


async def test_viewer_sees_no_write_tools_and_cannot_call_them(db_session, test_user):
    test_user.role = "viewer"
    names = {d["name"] for d in registry.declarations_for(test_user)}
    assert "get_nodes" in names and "query_events" in names
    assert not any(n.startswith("propose_") for n in names)
    out = await registry.dispatch("propose_scan_nodes", {"node_ids": [str(uuid.uuid4())]}, _ctx(db_session, test_user))
    assert out == {"error": "Your role cannot use this tool"}
    test_user.role = "owner"
    assert any(n.startswith("propose_") for n in {d["name"] for d in registry.declarations_for(test_user)})


async def test_camera_map_one_card_many_links(db_session, test_user, auth_client):
    site, (gate, yard, dock) = await _estate(db_session, test_user.org_id)
    out = await control.propose_camera_map(_ctx(db_session, test_user), str(site.id), [
        {"camera_a_id": str(gate.id), "camera_b_id": str(yard.id), "label": "drive"},
        {"camera_a_id": str(yard.id), "camera_b_id": str(dock.id)},
    ])
    assert out["risk"] == "low"
    assert "Gate ↔ Yard (drive)" in out["summary"] and "Yard ↔ Dock" in out["summary"]
    assert not (await db_session.scalars(select(CameraConnection))).all()
    assert (await _apply(auth_client, out)).status_code == 200
    assert len((await db_session.scalars(select(CameraConnection))).all()) == 2


async def test_alert_starts_in_shadow_and_goes_live_by_card(db_session, test_user, auth_client):
    ctx = _ctx(db_session, test_user)
    out = await registry.dispatch("propose_alert_rule", {
        "name": "Night gate", "notify_channels": ["call"],
        "notify_contacts": [{"type": "call", "value": "+15550100"}],
    }, ctx)
    assert out["risk"] == "low" and "shadow mode" in out["summary"]
    assert (await _apply(auth_client, out)).status_code == 200
    rule = (await db_session.scalars(select(AlertRule))).one()
    assert rule.mode == "shadow"

    live = await control.propose_rule_change(ctx, str(rule.id), mode="live")
    assert live["risk"] == "high" and "LIVE" in live["summary"] and "Night gate" in live["summary"]
    assert (await _apply(auth_client, live)).status_code == 200
    await db_session.refresh(rule)
    assert rule.mode == "live"


async def test_webhook_connection_https_only(db_session, test_user, auth_client):
    ctx = _ctx(db_session, test_user)
    bad = await control.propose_webhook_connection(ctx, "Tickets", "http://example.com/hook")
    assert "error" in bad
    ok = await control.propose_webhook_connection(ctx, "Tickets", "https://example.com/hook",
                                                  min_severity="high")
    assert ok["risk"] == "medium" and "example.com/hook" in ok["summary"]
    assert (await _apply(auth_client, ok)).status_code == 200
    rule = (await db_session.scalars(select(AlertRule))).one()
    assert rule.notify_channels == ["webhook"] and rule.mode == "shadow" and rule.webhook_secret


async def test_claim_nodes_and_place_them(db_session, test_user, auth_client):
    site, _ = await _estate(db_session, test_user.org_id)
    provs = [
        DeviceProvision(device_id=uuid.uuid4(), code=code, pubkey="pk", machine_id=f"m-{code}",
                        status="waiting", expires_at=datetime.now(timezone.utc) + timedelta(minutes=10))
        for code in ("111111", "222222")
    ]
    db_session.add_all(provs)
    await db_session.flush()
    out = await control.propose_claim_nodes(_ctx(db_session, test_user),
                                            ["NW-111111", "222222", "NW-999999"], str(site.id))
    assert out["risk"] == "medium" and "NW-111111" in out["summary"] and "Warehouse" in out["summary"]
    resp = await _apply(auth_client, out)
    assert resp.status_code == 200
    agents = (await db_session.scalars(select(Agent))).all()
    assert len(agents) == 2 and all(a.site_id == site.id and a.org_id == test_user.org_id for a in agents)


async def test_claim_bad_code_shape_rejected(db_session, test_user):
    out = await control.propose_claim_nodes(_ctx(db_session, test_user), ["drop table"])
    assert "error" in out


async def test_node_site_and_pin(db_session, test_user, auth_client):
    site, (gate, *_rest) = await _estate(db_session, test_user.org_id)
    agent = Agent(org_id=test_user.org_id, machine_id="box-1", pubkey="pk", device_token_hash="x",
                  status="online", last_seen_at=datetime.now(timezone.utc))
    db_session.add(agent)
    await db_session.flush()
    ctx = _ctx(db_session, test_user)
    nodes = await control.get_nodes(ctx)
    assert nodes["nodes"][0]["online"] is True
    placed = await control.propose_node_site(ctx, str(agent.id), str(site.id))
    assert (await _apply(auth_client, placed)).status_code == 200
    await db_session.refresh(agent)
    assert agent.site_id == site.id
    pin = await control.propose_pin_camera(ctx, str(gate.id), str(agent.id))
    assert "Pin Gate" in pin["summary"]
    assert (await _apply(auth_client, pin)).status_code == 200
    await db_session.refresh(gate)
    assert gate.pinned_agent_id == agent.id


async def test_scan_offline_node_is_409(db_session, test_user, auth_client):
    agent = Agent(org_id=test_user.org_id, machine_id="box-2", pubkey="pk", device_token_hash="x", status="offline")
    db_session.add(agent)
    await db_session.flush()
    out = await control.propose_scan_nodes(_ctx(db_session, test_user), [str(agent.id)])
    assert (await _apply(auth_client, out)).status_code == 409


async def test_tampered_payload_refused(db_session, test_user, auth_client):
    site, (gate, yard, _) = await _estate(db_session, test_user.org_id)
    prop = await create_proposal(_ctx(db_session, test_user), "camera_map",
                                 {"links": [{"camera_a_id": str(gate.id), "camera_b_id": str(yard.id)}]}, site.id)
    prop.payload = {**prop.payload, "links": prop.payload["links"] * 2}
    await db_session.flush()
    resp = await auth_client.post(f"/api/assistant/proposals/{prop.id}/apply")
    assert resp.status_code == 409


async def test_proposal_caps(db_session, test_user, monkeypatch):
    ctx = _ctx(db_session, test_user)
    rule = {"name": "r", "notify_channels": ["email"], "notify_contacts": [{"type": "email", "value": "a@b.co"}]}
    for _ in range(guardrails.MAX_PROPOSALS_PER_TURN):
        await create_proposal(ctx, "alert_rule", rule, None)
    with pytest.raises(ValueError, match="Too many proposals in one turn"):
        await create_proposal(ctx, "alert_rule", rule, None)
    monkeypatch.setattr(guardrails, "MAX_PENDING_PER_USER", guardrails.MAX_PROPOSALS_PER_TURN)
    with pytest.raises(ValueError, match="unconfirmed"):
        await create_proposal(_ctx(db_session, test_user), "alert_rule", rule, None)


async def test_pending_cards_listed(db_session, test_user, auth_client):
    await create_proposal(_ctx(db_session, test_user), "alert_rule", {
        "name": "r", "notify_channels": ["email"], "notify_contacts": [{"type": "email", "value": "a@b.co"}]}, None)
    resp = await auth_client.get("/api/assistant/proposals")
    assert resp.status_code == 200 and len(resp.json()) == 1 and resp.json()[0]["risk"] == "low"


def test_bound_result_sanitises_and_caps():
    out = guardrails.bound_result({"d": "ok\x1b[31mred‮", "items": list(range(200))})
    assert out["d"] == "ok[31mred"
    assert out["items"][-1] == {"truncated": 150}
    assert "_note" in out
    big = guardrails.bound_result({"x": "y" * 50_000})
    assert big["truncated"] is True and len(big["partial"]) == guardrails.MAX_RESULT_CHARS


async def test_repeated_identical_calls_end_the_turn(monkeypatch):
    calls = []

    async def fake_dispatch(name, args, ctx):
        calls.append(name)
        return {"ok": True}

    call = SimpleNamespace(name="get_nodes", args={})
    monkeypatch.setattr(loop, "dispatch", fake_dispatch)
    monkeypatch.setattr(loop, "_function_calls", lambda _: [call])
    monkeypatch.setattr(loop, "_model_turn", lambda r: None)
    monkeypatch.setattr(loop, "_tool_result_turn", lambda n, r: None)
    monkeypatch.setattr(loop, "_build_contents", lambda h, m: [])
    spend = AsyncMock()
    spend.try_charge.return_value = True
    result = await loop.run_turn(client=AsyncMock(), spend=spend,
                                 ctx=SimpleNamespace(org_id=uuid.uuid4(), user=None),
                                 history=[], user_message="x")
    assert result.stopped_early and "repeating" in result.text
    assert calls == ["get_nodes"]
