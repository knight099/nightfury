"""alert_history.delivered_at; agent cpu/memory from heartbeat

Revision ID: b6c8d0e2f4a6
Revises: a5b7c9d1e3f5
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b6c8d0e2f4a6"
down_revision: Union[str, None] = "a5b7c9d1e3f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("alert_history", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agents", sa.Column("cpu_percent", sa.Float(), nullable=True))
    op.add_column("agents", sa.Column("memory_used_mb", sa.Integer(), nullable=True))
    op.add_column("agents", sa.Column("memory_total_mb", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "memory_total_mb")
    op.drop_column("agents", "memory_used_mb")
    op.drop_column("agents", "cpu_percent")
    op.drop_column("alert_history", "delivered_at")
