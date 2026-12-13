"""Postgres row-level security: the database-side backstop for tenant isolation.

Every endpoint still filters by ``org_id`` and ``scope_to_sites`` itself. RLS
is the second wall: if a query forgets its filter, Postgres returns nothing
from another org instead of leaking it.

How it is keyed: after authenticating a user, ``apply_tenant_scope`` stores the
caller's org (and, for site-restricted users, their site list) on the
SQLAlchemy session. An ``after_begin`` listener writes them into
transaction-local settings (``set_config(..., true)``) at the start of every
transaction on that session, so a mid-request commit cannot drop the scope
and nothing leaks to the next user of a pooled connection.

When the settings are absent (super admin, device-token ``/internal`` calls,
the scheduler, the dispatcher, migrations) the policies allow every row:
those paths are cross-org by design and keep their own filters.

Postgres superusers and roles with BYPASSRLS ignore these policies, so the
app must connect as an ordinary role. Tables use FORCE ROW LEVEL SECURITY
because the app role usually owns them, and an owner bypasses plain RLS.
"""

from __future__ import annotations

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

ORG_SETTING = "app.org_id"
SITES_SETTING = "app.site_ids"

# Tables keyed by org_id. users, ai_usage and chat_messages allow a null
# org_id (the super admin's rows): ``org_id = <caller>`` is false for those,
# so tenants never see them. Login and device auth look users and agents up
# before any scope exists, when the policy allows every row.
# Excluded on purpose: agent_pair_codes and device_provisions (a claim moves a
# row from no org to the claimer's, which WITH CHECK on the old row's org
# would refuse); audit_log has its own deny-to-tenants policy below.
ORG_TABLES = (
    "agent_specs",
    "agent_deployments",
    "sites",
    "cameras",
    "events",
    "alert_rules",
    "alert_history",
    "digests",
    "digest_preferences",
    "edge_ai_usage",
    "camera_connections",
    "footfall_counts",
    "setup_runs",
    "camera_setup_proposals",
    "assistant_proposals",
    "occupancy_counts",
    "users",
    "agents",
    "ai_usage",
    "chat_messages",
    "person_sightings",
)

# Super-admin-only tables: invisible to and unwritable from any tenant-scoped
# session. The audit writers (admin impersonate, audit middleware) run
# unscoped.
ADMIN_ONLY_TABLES = ("audit_log",)

# Tables also restricted to the caller's sites, matching scope_to_sites().
SITE_TABLES = {"events": "site_id", "cameras": "site_id", "sites": "id", "person_sightings": "site_id"}

_ORG = f"NULLIF(current_setting('{ORG_SETTING}', true), '')"
_SITES = f"NULLIF(current_setting('{SITES_SETTING}', true), '')"


def policy_expr(table: str) -> str:
    expr = f"({_ORG} IS NULL OR org_id = {_ORG}::uuid)"
    col = SITE_TABLES.get(table)
    if col:
        expr += f" AND ({_SITES} IS NULL OR {col} = ANY(string_to_array({_SITES}, ',')::uuid[]))"
    return expr


def enable_statements() -> list[str]:
    stmts = []
    for t in ORG_TABLES:
        e = policy_expr(t)
        stmts += [
            f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_isolation ON {t}",
            f"CREATE POLICY tenant_isolation ON {t} USING ({e}) WITH CHECK ({e})",
        ]
    for t in ADMIN_ONLY_TABLES:
        stmts += [
            f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY",
            f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY",
            f"DROP POLICY IF EXISTS tenant_isolation ON {t}",
            f"CREATE POLICY tenant_isolation ON {t} USING ({_ORG} IS NULL) WITH CHECK ({_ORG} IS NULL)",
        ]
    return stmts


def disable_statements() -> list[str]:
    stmts = []
    for t in ORG_TABLES + ADMIN_ONLY_TABLES:
        stmts += [
            f"DROP POLICY IF EXISTS tenant_isolation ON {t}",
            f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY",
            f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY",
        ]
    return stmts


_KEY = "rls_scope"


def _write_settings(conn, scope: dict[str, str]) -> None:
    for name, value in scope.items():
        conn.execute(text("SELECT set_config(:n, :v, true)"), {"n": name, "v": value})


@event.listens_for(Session, "after_begin")
def _scope_new_transaction(session: Session, transaction, connection) -> None:
    scope = session.info.get(_KEY)
    if scope:
        _write_settings(connection, scope)


async def apply_tenant_scope(db: AsyncSession, user) -> None:
    """Scope every remaining query on ``db`` to ``user``'s org and sites."""
    if user.role == "super_admin" or user.org_id is None:
        db.info.pop(_KEY, None)
        return
    scope = {ORG_SETTING: str(user.org_id), SITES_SETTING: ""}
    if user.sites_access:
        scope[SITES_SETTING] = ",".join(str(s) for s in user.sites_access)
    db.info[_KEY] = scope
    # The user lookup already opened this request's transaction.
    for name, value in scope.items():
        await db.execute(text("SELECT set_config(:n, :v, true)"), {"n": name, "v": value})


async def inactive_policies(db: AsyncSession) -> list[str]:
    """Check the runtime connection, including roles that bypass FORCE RLS."""
    rows = await db.execute(text("""
        SELECT name FROM unnest(CAST(:names AS text[])) AS t(name)
        WHERE NOT COALESCE(row_security_active(to_regclass(name)), false)
           OR NOT EXISTS (SELECT 1 FROM pg_policy
                          WHERE polrelid = to_regclass(name)
                            AND polname = 'tenant_isolation')
        ORDER BY name
    """), {"names": list(ORG_TABLES + ADMIN_ONLY_TABLES)})
    return list(rows.scalars())
