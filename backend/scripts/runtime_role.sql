-- Run once as migration owner. Set a password separately in the provider.
-- Use this login for API traffic only. Keep migrations on the owner role.
BEGIN;
CREATE ROLE nightwatch_runtime LOGIN NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO nightwatch_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO nightwatch_runtime;
REVOKE ALL ON public.alembic_version FROM nightwatch_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO nightwatch_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO nightwatch_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO nightwatch_runtime;
COMMIT;
-- After switching the API connection, set REQUIRE_TENANT_RLS=true.
