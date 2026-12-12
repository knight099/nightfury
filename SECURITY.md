# Nightwatch security and release checks

## Before deployment

- Rotate any credentials copied into chat, logs or tickets. For Neon, create a dedicated application role without superuser or BYPASSRLS privileges. Update every affected Vercel environment, redeploy, revoke the old credential and verify that the old connection no longer works. Keep migration credentials separate.
- Apply migrations, then set REQUIRE_TENANT_RLS=true on the backend. Verify startup succeeds with the runtime role. Background services, device authentication and super admins still require explicit authorization because they can operate without user-scoped database settings.
- Use independent random values for SECRET_KEY, WORKER_API_KEY and STREAM_TOKEN_SECRET. Disable DEBUG. Keep Redis private with authentication and TLS. Enable rate limiting and configure the trusted proxy boundary for your deployment.
- Set APP_PUBLIC_URL and DASHBOARD_BASE_URL to trusted HTTPS frontend URLs. List additional exact, trusted origins in CORS_EXTRA_ORIGINS, separated by commas. Remove retired preview domains. Check login, pairing and playback from the intended origin. Browser origin checks supplement server authorization.
- The frontend blocks embedding and sends no referrer. Verify integrations before rollout. API responses under /api and /internal use no-store. Ensure CDN rules respect it.
- Configure webhook receivers using the scoped admin endpoint POST /api/alerts/rules/{rule_id}/webhook-secret. Store its response in a secret manager and never log it. Ordinary alert responses omit signing keys. Validate delivery signatures and restrict outbound traffic at the network layer.

## Assistant and device boundaries

Tool results are untrusted data. The assistant can propose changes. Only the proposal creator with current admin privileges can apply them. Other admins need their own proposal. Check the recipients and camera scope before confirming. Recreate older pending alert cards that omit recipients. Application and rejection lock the same row. The assistant has a 20 message per minute session limit, an 8,000 character message limit and a maximum of 12 tool calls across five iterations. Model spend controls and Redis availability are separate operational checks.

Device signaling replies must come from the same active socket as the request. Exercise reconnects, logout and device revocation with a staging device before release. Verify access to another organization's data is denied for each role and check that site restrictions survive role changes. Use synthetic data for provider evaluations. Test monitoring continuity during provider and Redis outages.

## Regression checks

Use an isolated PostgreSQL test database and Redis instance. The backend test fixtures drop tables. Never point TEST_DATABASE_URL at a deployed database, even through a different hostname or role. Run the backend suite with `uv run --frozen python -m pytest tests/` from backend. Run the Python pipeline suite from agent/pipeline and the production frontend build from frontend. Review dependency alerts, cloud role grants, backup restoration and incident response separately before a production release.
