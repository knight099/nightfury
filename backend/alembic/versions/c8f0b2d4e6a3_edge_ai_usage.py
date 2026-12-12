"""edge_ai_usage: provider-reported vision token usage per camera

Revision ID: c8f0b2d4e6a3
Revises: b6e8a0c2d4f1
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c8f0b2d4e6a3"
down_revision: Union[str, None] = "b6e8a0c2d4f1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "edge_ai_usage",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("sites.id"), nullable=False),
        sa.Column("camera_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("cameras.id"), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("bucket_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_edge_ai_usage_org_bucket", "edge_ai_usage", ["org_id", "bucket_at"])
    op.create_index("ix_edge_ai_usage_camera_bucket", "edge_ai_usage", ["camera_id", "bucket_at"])


def downgrade() -> None:
    op.drop_index("ix_edge_ai_usage_camera_bucket", table_name="edge_ai_usage")
    op.drop_index("ix_edge_ai_usage_org_bucket", table_name="edge_ai_usage")
    op.drop_table("edge_ai_usage")
