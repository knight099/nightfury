"""Task agents: specs compiled by the shared Rust runtime, placed on nodes.

The compiler is `nwagent` (agent/pipeline/nwagent, built with maturin): the
same code validates a spec here and runs the plan on the edge node, so a
spec accepted in the dashboard is a spec the box can run.

Sources that look like UUIDs are cameras and must be cameras of the spec's
site that the caller can see. Any other source id (a microphone or sensor
the node declares locally, e.g. `mic-stump`) is node-local and needs an
explicit `node_id`. An agent runs on exactly one node: the node analysing
all its cameras. Cameras split over two nodes make the deployment `split`
(pin them to one box); cameras no box analyses make it `unplaced`.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select

from app.core.dependencies import require_role, scope_to_sites
from app.models.agent import Agent
from app.models.agent_spec import AgentDeployment, AgentSpecRow
from app.models.camera import Camera
from app.models.site import Site
from app.models.user import User

ACTIVE = ("shadow", "live")
STATUSES = ("shadow", "live", "paused", "archived")
MAX_SPECS_PER_SITE = 50


def compiler():
    try:
        import nwagent  # type: ignore
    except ImportError:  # pragma: no cover - depends on the wheel being installed
        return None
    return nwagent


def _text(spec: Any) -> str:
    if isinstance(spec, str):
        return spec
    return json.dumps(spec)


def compile_spec(spec: Any) -> tuple[dict | None, list[dict]]:
    """(plan, issues). Raises 503 when the compiler is not installed."""
    nw = compiler()
    if nw is None:
        raise HTTPException(status_code=503, detail="Agent compiler (nwagent) is not installed")
    text = _text(spec)
    if len(text) > 256 * 1024:
        return None, [{"path": "", "message": "spec larger than 256 KiB"}]
    try:
        return json.loads(nw.compile_spec(text)), []
    except ValueError as exc:
        try:
            return None, json.loads(str(exc))
        except ValueError:
            return None, [{"path": "", "message": str(exc)[:300]}]


def _as_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


async def load_site(db, user: User, site_id: uuid.UUID) -> Site:
    q = select(Site).where(Site.id == site_id, Site.deleted_at.is_(None))
    if user.role != "super_admin":
        q = q.where(Site.org_id == user.org_id)
    q = scope_to_sites(q, Site.id, user)
    site = (await db.execute(q)).scalar_one_or_none()
    if site is None:
        raise HTTPException(status_code=404, detail="Site not found")
    return site


async def camera_sources(db, user: User | None, site: Site, plan: dict) -> tuple[list[Camera], list[str]]:
    """(cameras, node-local source ids). 404 when a camera id is not a
    visible camera of this site."""
    ids = plan["spec"]["sources"]
    cam_ids = [u for u in (_as_uuid(s) for s in ids) if u is not None]
    local = [s for s in ids if _as_uuid(s) is None]
    cams: list[Camera] = []
    if cam_ids:
        q = select(Camera).where(
            Camera.id.in_(cam_ids), Camera.org_id == site.org_id,
            Camera.site_id == site.id, Camera.deleted_at.is_(None),
        )
        if user is not None:
            q = scope_to_sites(q, Camera.site_id, user)
        cams = list((await db.execute(q)).scalars().all())
        if len(cams) != len(set(cam_ids)):
            raise HTTPException(status_code=404, detail="Every camera source must be a camera at this site")
    return cams, local


def placement(cams: list[Camera], local: list[str], node_id: uuid.UUID | None) -> tuple[uuid.UUID | None, str, str | None]:
    """(node, state, error) for a spec's sources."""
    nodes = {c.agent_id for c in cams}
    if None in nodes:
        return None, "unplaced", "A camera is not analysed by any edge box"
    if len(nodes) > 1:
        return None, "split", "Cameras are on different edge boxes; pin them to one box"
    node = next(iter(nodes)) if nodes else node_id
    if node is None:
        return None, "unplaced", "No camera sources: choose the edge box (node_id) that has these sources"
    if node_id is not None and node != node_id:
        return None, "split", "The cameras are on a different edge box than node_id"
    return node, "pending", None


async def _bump(db, node: uuid.UUID | None) -> None:
    from app.services.camera_placement import bump_assignment_version

    if node is not None:
        await bump_assignment_version(db, node)


async def deploy(db, row: AgentSpecRow, user: User | None = None) -> AgentDeployment:
    """Place (or stop) the spec and tell the affected nodes."""
    site = await db.get(Site, row.site_id)
    dep = (
        await db.execute(select(AgentDeployment).where(AgentDeployment.agent_spec_id == row.id))
    ).scalar_one_or_none()
    old_node = dep.node_id if dep else None
    if row.status in ACTIVE:
        cams, local = await camera_sources(db, None, site, row.plan)
        node, state, err = placement(cams, local, row.node_id)
    else:
        node, state, err = None, "stopped", None
    if dep is None:
        dep = AgentDeployment(org_id=row.org_id, agent_spec_id=row.id, plan_hash=row.plan_hash)
        db.add(dep)
    # A placed plan the node already confirmed (running) or refused (error)
    # keeps that state until the node, the plan or the placement changes.
    same_place = dep.node_id == node and dep.plan_hash == row.plan_hash
    settled = state == "pending" and dep.state in ("pending", "running", "error")
    changed = not (same_place and (settled or dep.state == state))
    if changed:
        dep.node_id = node
        dep.plan_hash = row.plan_hash
        dep.state = state
        dep.last_error = err
        await db.flush()
        await _bump(db, node)
        if old_node != node:
            await _bump(db, old_node)
    return dep


async def save(
    db, user: User, *, site_id: uuid.UUID, spec: Any, status: str = "shadow",
    node_id: uuid.UUID | None = None, agent_spec_id: uuid.UUID | None = None,
) -> AgentSpecRow:
    require_role(user, "admin")
    if status not in ACTIVE + ("paused",):
        raise HTTPException(status_code=400, detail="status must be shadow, live or paused")
    plan, issues = compile_spec(spec)
    if issues:
        raise HTTPException(status_code=422, detail={"issues": issues})
    site = await load_site(db, user, site_id)
    await camera_sources(db, user, site, plan)
    if node_id is not None:
        q = select(Agent).where(Agent.id == node_id, Agent.org_id == site.org_id)
        q = scope_to_sites(q, Agent.site_id, user)
        node = (await db.execute(q)).scalar_one_or_none()
        if node is None or (node.site_id is not None and node.site_id != site.id):
            raise HTTPException(status_code=404, detail="Edge box not found at this site")
    slug = plan["spec"]["agent"]
    if agent_spec_id is not None:
        row = await get_row(db, user, agent_spec_id)
        if row.status == "archived":
            raise HTTPException(status_code=409, detail="Archived agents cannot be changed")
        if row.slug != slug:
            raise HTTPException(status_code=409, detail="The spec's agent name differs from this agent")
        if row.plan_hash != plan["hash"]:
            row.revision += 1
    else:
        existing = (
            await db.execute(select(AgentSpecRow).where(AgentSpecRow.org_id == site.org_id, AgentSpecRow.slug == slug))
        ).scalar_one_or_none()
        if existing is not None:
            raise HTTPException(status_code=409, detail=f"An agent named '{slug}' already exists")
        count = len((await db.execute(
            select(AgentSpecRow.id).where(AgentSpecRow.site_id == site.id, AgentSpecRow.status != "archived")
        )).all())
        if count >= MAX_SPECS_PER_SITE:
            raise HTTPException(status_code=409, detail="Too many agents at this site")
        row = AgentSpecRow(org_id=site.org_id, site_id=site.id, slug=slug, created_by=user.id)
        db.add(row)
    row.spec = plan["spec"]
    row.plan = plan
    row.plan_hash = plan["hash"]
    row.description = plan["spec"].get("description")
    row.status = status
    row.node_id = node_id
    await db.flush()
    await deploy(db, row, user)
    return row


async def get_row(db, user: User, agent_spec_id: uuid.UUID) -> AgentSpecRow:
    q = select(AgentSpecRow).where(AgentSpecRow.id == agent_spec_id)
    if user.role != "super_admin":
        q = q.where(AgentSpecRow.org_id == user.org_id)
    q = scope_to_sites(q, AgentSpecRow.site_id, user)
    row = (await db.execute(q)).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return row


async def set_status(db, user: User, agent_spec_id: uuid.UUID, status: str) -> AgentSpecRow:
    require_role(user, "admin")
    if status not in STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status")
    row = await get_row(db, user, agent_spec_id)
    if row.status == "archived":
        raise HTTPException(status_code=409, detail="Archived agents cannot be changed")
    row.status = status
    await db.flush()
    await deploy(db, row, user)
    return row


async def sync_site(db, org_id: uuid.UUID, site_id: uuid.UUID | None) -> None:
    """Re-place a site's active agents (cameras moved between boxes)."""
    if site_id is None:
        return
    rows = (
        await db.execute(
            select(AgentSpecRow).where(
                AgentSpecRow.org_id == org_id, AgentSpecRow.site_id == site_id,
                AgentSpecRow.status.in_(ACTIVE),
            )
        )
    ).scalars().all()
    for row in rows:
        await deploy(db, row)


async def plans_for_node(db, agent: Agent) -> list[dict]:
    rows = (
        await db.execute(
            select(AgentSpecRow, AgentDeployment)
            .join(AgentDeployment, AgentDeployment.agent_spec_id == AgentSpecRow.id)
            .where(
                AgentDeployment.node_id == agent.id,
                AgentSpecRow.org_id == agent.org_id,
                AgentSpecRow.status.in_(ACTIVE),
            )
            .order_by(AgentSpecRow.created_at)
        )
    ).all()
    return [
        {"id": str(row.id), "status": row.status, "revision": row.revision, "plan": row.plan}
        for row, _dep in rows
    ]


async def record_report(db, agent: Agent, reports: list[dict]) -> None:
    """Apply the node's per-agent states from its heartbeat."""
    now = datetime.now(timezone.utc)
    for rep in reports[:200]:
        spec_id = _as_uuid(str(rep.get("id")))
        if spec_id is None:
            continue
        dep = (
            await db.execute(
                select(AgentDeployment).where(
                    AgentDeployment.agent_spec_id == spec_id,
                    AgentDeployment.node_id == agent.id,
                    AgentDeployment.org_id == agent.org_id,
                )
            )
        ).scalar_one_or_none()
        if dep is None:
            continue
        reported_hash = str(rep.get("plan_hash") or "")
        err = rep.get("error")
        if err:
            dep.state = "error"
            dep.last_error = str(err)[:500]
        elif reported_hash == dep.plan_hash:
            dep.state = "running"
            # Running, but the box lacks a model one of its skills needs.
            warn = rep.get("warning")
            dep.last_error = str(warn)[:500] if warn else None
        dep.emitted = int(rep.get("emitted") or 0)
        dep.muted = int(rep.get("muted") or 0)
        dep.reported_at = now


async def spec_for_event(db, org_id: uuid.UUID, metadata: dict) -> AgentSpecRow | None:
    spec_id = _as_uuid(str(metadata.get("agent_spec_id") or ""))
    if spec_id is None:
        return None
    return (
        await db.execute(select(AgentSpecRow).where(AgentSpecRow.id == spec_id, AgentSpecRow.org_id == org_id))
    ).scalar_one_or_none()


def summarise(plan: dict, names: dict[str, str]) -> str:
    """One templated sentence about what the plan does (never model-written)."""
    spec = plan["spec"]
    srcs = ", ".join(names.get(s, s) for s in spec["sources"])
    rules = "; ".join(
        f"{r.get('emit') or r['id']} [{r.get('severity', 'medium')}]" for r in spec["rules"][:8]
    )
    more = f" and {len(spec['rules']) - 8} more" if len(spec["rules"]) > 8 else ""
    cloud = (
        f" May ask cloud AI up to {spec['budget']['verify_per_day']} times a day."
        if plan.get("uses_cloud") else " Never calls cloud AI."
    )
    return f"Agent \"{spec['agent']}\" on {srcs}: {len(spec['rules'])} rule(s): {rules}{more}.{cloud}"


def row_dict(row: AgentSpecRow, dep: AgentDeployment | None) -> dict:
    return {
        "id": str(row.id),
        "site_id": str(row.site_id),
        "name": row.slug,
        "description": row.description,
        "status": row.status,
        "revision": row.revision,
        "plan_hash": row.plan_hash,
        "spec": row.spec,
        "skills": {k: sorted(v) for k, v in (row.plan.get("skills") or {}).items()},
        "uses_cloud": bool(row.plan.get("uses_cloud")),
        "node_id": str(dep.node_id) if dep and dep.node_id else None,
        "deployment": dep.state if dep else None,
        "deployment_error": dep.last_error if dep else None,
        "emitted": dep.emitted if dep else 0,
        "muted": dep.muted if dep else 0,
        "reported_at": dep.reported_at.isoformat() if dep and dep.reported_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
