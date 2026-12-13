"""Task agents (`/api/agent-specs`): validate, create, change status.

The controller chat creates them through confirm cards (proposal kind
`agent_spec`); these routes serve the dashboard and the same service.
"""

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import get_current_user, scope_to_sites
from app.models.agent_spec import AgentDeployment, AgentSpecRow
from app.models.user import User
from app.services import agent_specs

router = APIRouter(prefix="/api/agent-specs", tags=["agent-specs"])


class ValidateRequest(BaseModel):
    spec: Any = Field(description="YAML/JSON text or an object")


class SaveRequest(BaseModel):
    site_id: uuid.UUID
    spec: Any
    status: Literal["shadow", "live", "paused"] = "shadow"
    node_id: uuid.UUID | None = None


class StatusRequest(BaseModel):
    status: Literal["shadow", "live", "paused", "archived"]


async def _with_dep(db, rows: list[AgentSpecRow]) -> list[dict]:
    if not rows:
        return []
    deps = {
        d.agent_spec_id: d
        for d in (
            await db.execute(select(AgentDeployment).where(AgentDeployment.agent_spec_id.in_([r.id for r in rows])))
        ).scalars()
    }
    return [agent_specs.row_dict(r, deps.get(r.id)) for r in rows]


@router.get("")
async def list_specs(
    site_id: uuid.UUID | None = None,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    q = select(AgentSpecRow).order_by(AgentSpecRow.created_at.desc())
    if user.role != "super_admin":
        q = q.where(AgentSpecRow.org_id == user.org_id)
    q = scope_to_sites(q, AgentSpecRow.site_id, user)
    if site_id is not None:
        q = q.where(AgentSpecRow.site_id == site_id)
    if not include_archived:
        q = q.where(AgentSpecRow.status != "archived")
    rows = list((await db.execute(q.limit(200))).scalars().all())
    return {"agents": await _with_dep(db, rows)}


@router.post("/validate")
async def validate_spec(body: ValidateRequest, user: User = Depends(get_current_user)):
    plan, issues = agent_specs.compile_spec(body.spec)
    if issues:
        return {"valid": False, "issues": issues}
    return {
        "valid": True,
        "issues": [],
        "plan_hash": plan["hash"],
        "skills": plan["skills"],
        "uses_cloud": plan["uses_cloud"],
        "summary": agent_specs.summarise(plan, {}),
    }


@router.get("/{agent_spec_id}")
async def get_spec(
    agent_spec_id: uuid.UUID,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    row = await agent_specs.get_row(db, user, agent_spec_id)
    return (await _with_dep(db, [row]))[0]


@router.post("", status_code=201)
async def create_spec(
    body: SaveRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    row = await agent_specs.save(
        db, user, site_id=body.site_id, spec=body.spec, status=body.status, node_id=body.node_id
    )
    return (await _with_dep(db, [row]))[0]


@router.put("/{agent_spec_id}")
async def update_spec(
    agent_spec_id: uuid.UUID,
    body: SaveRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    row = await agent_specs.save(
        db, user, site_id=body.site_id, spec=body.spec, status=body.status,
        node_id=body.node_id, agent_spec_id=agent_spec_id,
    )
    return (await _with_dep(db, [row]))[0]


@router.post("/{agent_spec_id}/status")
async def change_status(
    agent_spec_id: uuid.UUID,
    body: StatusRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    user: User = Depends(get_current_user),
):
    row = await agent_specs.set_status(db, user, agent_spec_id, body.status)
    return (await _with_dep(db, [row]))[0]
