"""events.client_event_id (idempotent edge delivery); agent event backlog

Revision ID: f4a6b8c0d2e3
Revises: e3c5d7f9a1b2
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f4a6b8c0d2e3"
down_revision: Union[str, None] = "e3c5d7f9a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("events", sa.Column("client_event_id", sa.String(64), nullable=True))
    op.create_index(
        "uq_events_org_client_event_id",
        "events",
        ["org_id", "client_event_id"],
        unique=True,
        postgresql_where=sa.text("client_event_id IS NOT NULL"),
    )
    op.add_column("agents", sa.Column("event_backlog", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("agents", sa.Column("event_backlog_oldest_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "event_backlog_oldest_seconds")
    op.drop_column("agents", "event_backlog")
    op.drop_index("uq_events_org_client_event_id", table_name="events")
    op.drop_column("events", "client_event_id")
