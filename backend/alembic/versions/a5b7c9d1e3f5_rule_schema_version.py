"""alert_rules.schema_version (rule format version)

Revision ID: a5b7c9d1e3f5
Revises: f4a6b8c0d2e3
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a5b7c9d1e3f5"
down_revision: Union[str, None] = "f4a6b8c0d2e3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "alert_rules",
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("alert_rules", "schema_version")
