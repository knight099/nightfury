"""person_sightings for cross-camera re-identification

Revision ID: e9f1a3b5c7d9
Revises: d8e0f2a4b6c8

RLS statements are frozen copies of app.core.rls at the time of writing.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e9f1a3b5c7d9"
down_revision: Union[str, None] = "d8e0f2a4b6c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ORG = "NULLIF(current_setting('app.org_id', true), '')"
_SITES = "NULLIF(current_setting('app.site_ids', true), '')"
_EXPR = (
    f"({_ORG} IS NULL OR org_id = {_ORG}::uuid) AND "
    f"({_SITES} IS NULL OR site_id = ANY(string_to_array({_SITES}, ',')::uuid[]))"
)


def upgrade() -> None:
    op.create_table(
        "person_sightings",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("org_id", sa.UUID(), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("site_id", sa.UUID(), sa.ForeignKey("sites.id"), nullable=False),
        sa.Column("camera_id", sa.UUID(), sa.ForeignKey("cameras.id"), nullable=False),
        sa.Column("event_id", sa.UUID(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("bbox", postgresql.JSONB(), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("embedding", postgresql.ARRAY(sa.REAL()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_person_sightings_site_time", "person_sightings", ["org_id", "site_id", "timestamp"])
    op.create_index("ix_person_sightings_event", "person_sightings", ["event_id"])
    op.execute("ALTER TABLE person_sightings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE person_sightings FORCE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON person_sightings")
    op.execute(f"CREATE POLICY tenant_isolation ON person_sightings USING ({_EXPR}) WITH CHECK ({_EXPR})")


def downgrade() -> None:
    op.drop_table("person_sightings")
