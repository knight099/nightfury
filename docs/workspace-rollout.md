# Nightwatch workspace rollout

## Frontend

The classic dashboard links to **Try the new workspace** at `/app`. Set
`NEXT_PUBLIC_NEW_UI=true` at build time to send logins straight to the
overview. With the flag off, Settings also links back to the classic dashboard.
Set `NEXT_PUBLIC_API_URL` to the intended API before building.

Check an owner, a site-limited viewer and a superadmin. Verify camera assignments,
open events, device setup and the ability to return from impersonation.
An online status and an assignment alone do not verify detection. Complete the
device wizard and walk test on physical hardware before relying on alerts.

## Backend

1. Run `python -m alembic upgrade head` using the migration owner.
2. Review `backend/scripts/runtime_role.sql` against the target schema. It
   assumes a dedicated application database and grants access to all public
   tables except the migration ledger. Run once as migration owner. Set a
   generated password via the provider and keep it in the deployment secret store.
3. Set the API database connection to the runtime login. Keep the migration
   connection separate. Check for the startup warning about inactive policies.
4. Verify `SELECT row_security_active('events'), row_security_active('cameras')`
   returns true for both on the API connection. Confirm cross-organization
   isolation with two test users, then set `REQUIRE_TENANT_RLS=true` to make a
   failed check stop startup. The default is warning only. Existing policies
   allow unscoped system sessions, so per-request scoping remains essential.
5. Use a persistent API process with Redis and the action worker enabled for
   WebSockets, retries and scheduled jobs. Use one scheduler instance. Do not
   rely on request-only function lifetimes for these jobs. Verify Redis permits
   Lua EVAL across both alert keys. The new key format resets existing cooldowns
   once at rollout. Avoid overlapping old and new ingest workers.
6. Check a silent rule, switch it live, then test low-to-critical and repeated
   critical events. Verify delivery with a dedicated test recipient. Redis
   suppression and PostgreSQL queue insertion remain separate operations.

Use a disposable database for pytest. Its fixtures drop tables.
