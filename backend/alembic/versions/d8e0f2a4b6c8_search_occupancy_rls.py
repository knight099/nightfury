"""full-text search on events, occupancy buckets, RLS on remaining tables

Revision ID: d8e0f2a4b6c8
Revises: c7d9e1f3a5b7

RLS statements are frozen copies of app.core.rls at the time of writing.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d8e0f2a4b6c8"
down_revision: Union[str, None] = "c7d9e1f3a5b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SEARCH_SQL = (
    "to_tsvector('english', replace(coalesce(event_type, ''), '_', ' ') || ' ' || "
    "coalesce(description, '') || ' ' || coalesce(resolution_note, ''))"
)
_ORG = "NULLIF(current_setting('app.org_id', true), '')"
_EXPR = f"({_ORG} IS NULL OR org_id = {_ORG}::uuid)"
TENANT_TABLES = ("occupancy_counts", "users", "agents", "ai_usage", "chat_messages")


def upgrade() -> None:
    op.add_column(
        "events",
        sa.Column("search_vector", postgresql.TSVECTOR(), sa.Computed(SEARCH_SQL, persisted=True), nullable=True),
    )
    op.create_index("ix_events_search_vector", "events", ["search_vector"], postgresql_using="gin")

    op.create_table(
        "occupancy_counts",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("org_id", sa.UUID(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("site_id", sa.UUID(), sa.ForeignKey("sites.id"), nullable=False),
        sa.Column("camera_id", sa.UUID(), sa.ForeignKey("cameras.id"), nullable=False),
        sa.Column("zone_name", sa.String(100), nullable=False),
        sa.Column("bucket_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("peak", sa.Integer(), nullable=False),
        sa.Column("mean", sa.Float(), nullable=False),
        sa.Column("samples", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_occupancy_org_bucket", "occupancy_counts", ["org_id", "bucket_at"])
    op.create_index("ix_occupancy_camera_bucket", "occupancy_counts", ["camera_id", "bucket_at"])

    for t in TENANT_TABLES:
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {t}")
        op.execute(f"CREATE POLICY tenant_isolation ON {t} USING ({_EXPR}) WITH CHECK ({_EXPR})")
    op.execute("ALTER TABLE audit_log ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_log FORCE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON audit_log")
    op.execute(f"CREATE POLICY tenant_isolation ON audit_log USING ({_ORG} IS NULL) WITH CHECK ({_ORG} IS NULL)")


def downgrade() -> None:
    for t in TENANT_TABLES + ("audit_log",):
        if t == "occupancy_counts":
            continue
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {t}")
        op.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")
    op.drop_table("occupancy_counts")
    op.drop_index("ix_events_search_vector", table_name="events")
    op.drop_column("events", "search_vector")
