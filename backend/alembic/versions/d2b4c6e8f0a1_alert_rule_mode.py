"""alert_rules.mode: live / shadow

Revision ID: d2b4c6e8f0a1
Revises: c8f0b2d4e6a3
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d2b4c6e8f0a1"
down_revision: Union[str, None] = "c8f0b2d4e6a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "alert_rules",
        sa.Column("mode", sa.String(10), nullable=False, server_default="live"),
    )


def downgrade() -> None:
    op.drop_column("alert_rules", "mode")
