"""agent_specs + agent_deployments (task agents run by edge nodes), with RLS

Revision ID: c2e4a6b8d0f1
Revises: b1d3f5a7c9e2

RLS statements are frozen copies of app.core.rls at the time of writing.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c2e4a6b8d0f1"
down_revision: Union[str, None] = "b1d3f5a7c9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ORG = "NULLIF(current_setting('app.org_id', true), '')"
_EXPR = f"({_ORG} IS NULL OR org_id = {_ORG}::uuid)"
TABLES = ("agent_specs", "agent_deployments")


def upgrade() -> None:
    op.create_table(
        "agent_specs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("sites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("spec", postgresql.JSONB(), nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=False),
        sa.Column("plan_hash", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.Text(), nullable=False, server_default="shadow"),
        sa.Column("node_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('shadow','live','paused','archived')", name="ck_agent_specs_status"),
        sa.UniqueConstraint("org_id", "slug", name="uq_agent_specs_org_slug"),
    )
    op.create_index("ix_agent_specs_org_status", "agent_specs", ["org_id", "status"])
    op.create_table(
        "agent_deployments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_spec_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("agent_specs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("node_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("plan_hash", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("emitted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("muted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("agent_spec_id", name="uq_agent_deployments_spec"),
        sa.CheckConstraint(
            "state IN ('pending','running','error','split','unplaced','stopped')",
            name="ck_agent_deployments_state",
        ),
    )
    op.create_index("ix_agent_deployments_node", "agent_deployments", ["node_id"])
    for t in TABLES:
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {t}")
        op.execute(f"CREATE POLICY tenant_isolation ON {t} USING ({_EXPR}) WITH CHECK ({_EXPR})")


def downgrade() -> None:
    op.drop_index("ix_agent_deployments_node", table_name="agent_deployments")
    op.drop_table("agent_deployments")
    op.drop_index("ix_agent_specs_org_status", table_name="agent_specs")
    op.drop_table("agent_specs")
