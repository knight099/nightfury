"""Shared agent visibility and event attribution for the timeline and chat."""
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import scope_to_sites
from app.models.agent import Agent
from app.models.camera import Camera
from app.models.event import Event
from app.models.user import User


async def visible_agent(agent_id: uuid.UUID, user: User, db: AsyncSession) -> Agent:
    stmt = select(Agent).where(Agent.id == agent_id)
    if user.role != "super_admin":
        stmt = stmt.where(Agent.org_id == user.org_id)
    stmt = scope_to_sites(stmt, Agent.site_id, user)
    agent = (await db.execute(stmt)).scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return agent


def agent_events(agent: Agent):
    """Preserve original attribution after reassignment. Older rows lack a source."""
    source = Event.metadata_extra["source_agent_id"].astext
    current = select(Camera.id).where(
        Camera.org_id == agent.org_id, Camera.agent_id == agent.id, Camera.deleted_at.is_(None)
    )
    return and_(
        Event.org_id == agent.org_id,
        or_(source == str(agent.id), and_(source.is_(None), Event.camera_id.in_(current))),
    )
