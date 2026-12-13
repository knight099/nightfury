"""assistant_proposals: controller kinds, risk, payload digest, result id

Revision ID: b1d3f5a7c9e2
Revises: a7c9e1f3b5d7
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "b1d3f5a7c9e2"
down_revision: Union[str, None] = "a7c9e1f3b5d7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

KINDS = (
    "alert_rule", "camera_connection", "camera_map", "webhook_connection",
    "rule_change", "node_claim", "node_site", "node_scan", "node_pin",
    "setup_run", "agent_spec",
)


def upgrade() -> None:
    op.drop_constraint("ck_assistant_proposals_kind", "assistant_proposals", type_="check")
    op.create_check_constraint(
        "ck_assistant_proposals_kind", "assistant_proposals",
        "kind IN (" + ",".join(f"'{k}'" for k in KINDS) + ")",
    )
    op.add_column("assistant_proposals", sa.Column("risk", sa.Text(), nullable=False, server_default="low"))
    op.add_column("assistant_proposals", sa.Column("payload_digest", sa.Text(), nullable=True))
    op.add_column("assistant_proposals", sa.Column("result_id", UUID(as_uuid=True), nullable=True))
    op.create_check_constraint(
        "ck_assistant_proposals_risk", "assistant_proposals", "risk IN ('low','medium','high')"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM assistant_proposals WHERE kind NOT IN ('alert_rule','camera_connection')"
    )
    op.drop_constraint("ck_assistant_proposals_risk", "assistant_proposals", type_="check")
    op.drop_column("assistant_proposals", "result_id")
    op.drop_column("assistant_proposals", "payload_digest")
    op.drop_column("assistant_proposals", "risk")
    op.drop_constraint("ck_assistant_proposals_kind", "assistant_proposals", type_="check")
    op.create_check_constraint(
        "ck_assistant_proposals_kind", "assistant_proposals",
        "kind IN ('alert_rule','camera_connection')",
    )
