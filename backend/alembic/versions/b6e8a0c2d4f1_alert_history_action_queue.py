"""alert_history as the action queue

Adds attempts / next_attempt_at / last_error and a partial index on queued
rows so alerts can be delivered with retry by services/action_dispatcher
instead of inline in the event-ingest request.

Revision ID: b6e8a0c2d4f1
Revises: a3d5f7b9c1e2
Create Date: 2026-12-12 00:10:00
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b6e8a0c2d4f1"
down_revision: Union[str, None] = "a3d5f7b9c1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("alert_history", sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("alert_history", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alert_history", sa.Column("last_error", sa.Text(), nullable=True))
    op.alter_column("alert_history", "status", server_default=None)
    op.create_index(
        "ix_alert_history_queued",
        "alert_history",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )


def downgrade() -> None:
    op.drop_index("ix_alert_history_queued", table_name="alert_history")
    op.drop_column("alert_history", "last_error")
    op.drop_column("alert_history", "next_attempt_at")
    op.drop_column("alert_history", "attempts")
