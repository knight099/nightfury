import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AgentSpecRow(Base):
    """A task agent: a declarative spec (sources + rules) compiled by the
    shared Rust runtime (`nwagent`) into a plan that an edge node runs.

    Not to be confused with `agents`, which are the edge boxes themselves
    (called nodes in the controller). Status:
    - shadow: runs on the node, events are stored but never alert;
    - live: events alert through the normal rule engine;
    - paused: not sent to any node;
    - archived: kept for history, never sent.
    """

    __tablename__ = "agent_specs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('shadow','live','paused','archived')", name="ck_agent_specs_status"
        ),
        Index("ix_agent_specs_org_status", "org_id", "status"),
        UniqueConstraint("org_id", "slug", name="uq_agent_specs_org_slug"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    site_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sites.id", ondelete="CASCADE"), nullable=False
    )
    # The spec's own `agent:` identifier, unique per org.
    slug: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    spec: Mapped[dict] = mapped_column(JSONB, nullable=False)
    plan: Mapped[dict] = mapped_column(JSONB, nullable=False)
    plan_hash: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="shadow")
    # Optional: the node for an agent with no camera sources (audio/sensor
    # only), which cannot be placed by its cameras.
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AgentDeployment(Base):
    """Where a task agent runs and what the node last said about it."""

    __tablename__ = "agent_deployments"
    __table_args__ = (
        UniqueConstraint("agent_spec_id", name="uq_agent_deployments_spec"),
        Index("ix_agent_deployments_node", "node_id"),
        CheckConstraint(
            "state IN ('pending','running','error','split','unplaced','stopped')",
            name="ck_agent_deployments_state",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    agent_spec_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_specs.id", ondelete="CASCADE"), nullable=False
    )
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="SET NULL"), nullable=True
    )
    plan_hash: Mapped[str] = mapped_column(Text, nullable=False)
    # pending: sent, not yet confirmed; running: the node reported this plan
    # hash; error: the node refused or crashed it; split: its cameras are on
    # more than one node; unplaced: no node can run it; stopped: paused.
    state: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    emitted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    muted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
