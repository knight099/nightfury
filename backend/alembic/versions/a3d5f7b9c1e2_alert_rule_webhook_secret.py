"""alert_rules.webhook_secret

Per-rule HMAC secret for outbound webhooks, replacing signatures made with
the global SECRET_KEY (shared by every org and by session crypto).

Revision ID: a3d5f7b9c1e2
Revises: 80f8c57dc838
Create Date: 2026-12-12 00:00:00
"""
import secrets
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a3d5f7b9c1e2"
down_revision: Union[str, None] = "80f8c57dc838"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("alert_rules", sa.Column("webhook_secret", sa.String(64), nullable=True))
    # Existing rules get their own secret now, so every webhook is signed
    # with a per-rule key from the first delivery after deploy.
    # Generated in Python (secrets) rather than SQL, so no pgcrypto needed.
    conn = op.get_bind()
    ids = conn.execute(sa.text("SELECT id FROM alert_rules WHERE webhook_secret IS NULL")).scalars().all()
    for rule_id in ids:
        conn.execute(
            sa.text("UPDATE alert_rules SET webhook_secret = :s WHERE id = :id"),
            {"s": secrets.token_hex(32), "id": rule_id},
        )


def downgrade() -> None:
    op.drop_column("alert_rules", "webhook_secret")
