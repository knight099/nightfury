"""agents: power state reported by the box (asleep / off / awake)

Revision ID: a7c9e1f3b5d7
Revises: e9f1a3b5c7d9
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a7c9e1f3b5d7"
down_revision: Union[str, None] = "e9f1a3b5c7d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("power_state", sa.String(16), nullable=False, server_default="awake"))
    op.add_column("agents", sa.Column("power_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agents", sa.Column("last_sleep_from", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agents", sa.Column("last_sleep_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "last_sleep_seconds")
    op.drop_column("agents", "last_sleep_from")
    op.drop_column("agents", "power_changed_at")
    op.drop_column("agents", "power_state")
