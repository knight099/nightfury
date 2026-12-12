"""events.verification: Gemini's check before a call or siren

Revision ID: c7d9e1f3a5b7
Revises: b6c8d0e2f4a6
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7d9e1f3a5b7"
down_revision: Union[str, None] = "b6c8d0e2f4a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("events", sa.Column("verification", sa.String(12), nullable=True))
    op.add_column("events", sa.Column("verification_reason", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "verification_reason")
    op.drop_column("events", "verification")
