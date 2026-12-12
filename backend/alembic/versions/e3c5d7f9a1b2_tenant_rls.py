"""row-level security on tenant tables (backstop for org/site filters)

Revision ID: e3c5d7f9a1b2
Revises: d2b4c6e8f0a1

Statements are frozen copies of app.core.rls at the time of writing, so later
edits to that module do not rewrite history. Policies allow every row when
app.org_id is unset (super admin, /internal, scheduler).
"""
from typing import Sequence, Union

from alembic import op

revision: str = "e3c5d7f9a1b2"
down_revision: Union[str, None] = "d2b4c6e8f0a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UPGRADE = [
    'ALTER TABLE sites ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE sites FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON sites',
    "CREATE POLICY tenant_isolation ON sites USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[]))) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[])))",
    'ALTER TABLE cameras ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE cameras FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON cameras',
    "CREATE POLICY tenant_isolation ON cameras USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR site_id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[]))) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR site_id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[])))",
    'ALTER TABLE events ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE events FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON events',
    "CREATE POLICY tenant_isolation ON events USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR site_id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[]))) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid) AND (NULLIF(current_setting('app.site_ids', true), '') IS NULL OR site_id = ANY(string_to_array(NULLIF(current_setting('app.site_ids', true), ''), ',')::uuid[])))",
    'ALTER TABLE alert_rules ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE alert_rules FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON alert_rules',
    "CREATE POLICY tenant_isolation ON alert_rules USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE alert_history ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE alert_history FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON alert_history',
    "CREATE POLICY tenant_isolation ON alert_history USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE digests ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE digests FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON digests',
    "CREATE POLICY tenant_isolation ON digests USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE digest_preferences ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE digest_preferences FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON digest_preferences',
    "CREATE POLICY tenant_isolation ON digest_preferences USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE edge_ai_usage ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE edge_ai_usage FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON edge_ai_usage',
    "CREATE POLICY tenant_isolation ON edge_ai_usage USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE camera_connections ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE camera_connections FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON camera_connections',
    "CREATE POLICY tenant_isolation ON camera_connections USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE footfall_counts ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE footfall_counts FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON footfall_counts',
    "CREATE POLICY tenant_isolation ON footfall_counts USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE setup_runs ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE setup_runs FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON setup_runs',
    "CREATE POLICY tenant_isolation ON setup_runs USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE camera_setup_proposals ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE camera_setup_proposals FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON camera_setup_proposals',
    "CREATE POLICY tenant_isolation ON camera_setup_proposals USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
    'ALTER TABLE assistant_proposals ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE assistant_proposals FORCE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON assistant_proposals',
    "CREATE POLICY tenant_isolation ON assistant_proposals USING ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid)) WITH CHECK ((NULLIF(current_setting('app.org_id', true), '') IS NULL OR org_id = NULLIF(current_setting('app.org_id', true), '')::uuid))",
]

DOWNGRADE = [
    'DROP POLICY IF EXISTS tenant_isolation ON sites',
    'ALTER TABLE sites NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE sites DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON cameras',
    'ALTER TABLE cameras NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE cameras DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON events',
    'ALTER TABLE events NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE events DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON alert_rules',
    'ALTER TABLE alert_rules NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE alert_rules DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON alert_history',
    'ALTER TABLE alert_history NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE alert_history DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON digests',
    'ALTER TABLE digests NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE digests DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON digest_preferences',
    'ALTER TABLE digest_preferences NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE digest_preferences DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON edge_ai_usage',
    'ALTER TABLE edge_ai_usage NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE edge_ai_usage DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON camera_connections',
    'ALTER TABLE camera_connections NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE camera_connections DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON footfall_counts',
    'ALTER TABLE footfall_counts NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE footfall_counts DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON setup_runs',
    'ALTER TABLE setup_runs NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE setup_runs DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON camera_setup_proposals',
    'ALTER TABLE camera_setup_proposals NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE camera_setup_proposals DISABLE ROW LEVEL SECURITY',
    'DROP POLICY IF EXISTS tenant_isolation ON assistant_proposals',
    'ALTER TABLE assistant_proposals NO FORCE ROW LEVEL SECURITY',
    'ALTER TABLE assistant_proposals DISABLE ROW LEVEL SECURITY',
]


def upgrade() -> None:
    for stmt in UPGRADE:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWNGRADE:
        op.execute(stmt)
