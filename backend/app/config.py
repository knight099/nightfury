import os
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_db_url() -> str:
    from urllib.parse import urlparse, urlunparse
    pg_url = os.environ.get("POSTGRES_URL", "")
    if pg_url:
        # Strip query params (pgbouncer=true, sslmode=require, etc.)
        # asyncpg handles SSL via connect_args, not URL params
        parsed = urlparse(pg_url)
        clean = urlunparse(parsed._replace(query=""))
        clean = clean.replace("postgres://", "postgresql+asyncpg://", 1)
        clean = clean.replace("postgresql://", "postgresql+asyncpg://", 1)
        return clean
    return "postgresql+asyncpg://nightwatch:nightwatch@localhost:5432/nightwatch"


_PLACEHOLDER_PREFIX = "change-me"
_SECRET_FIELDS = ("secret_key", "worker_api_key", "stream_token_secret")
_MIN_SECRET_LEN = 16


class Settings(BaseSettings):
    app_name: str = "nightwatch-api"
    debug: bool = False
    secret_key: str = "change-me"

    database_url: str = _default_db_url()
    require_tenant_rls: bool = False
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # Must point at a dedicated, disposable database — never the same as
    # database_url. The test suite runs create_all/drop_all around every
    # test; pointed at the real database this destroys production/dev data.
    test_database_url: str = ""

    redis_url: str = "redis://localhost:6379/0"

    # Number of reverse proxies in front of the API that append to
    # X-Forwarded-For (Cloud Run / a load balancer = 1). The client IP used
    # for rate limiting is the entry that many hops from the right; anything
    # further left was written by the client and is ignored. 0 = ignore the
    # header and use the socket peer.
    trusted_proxy_hops: int = 1

    # Events of the same type in the same zone (or camera, if no zone) at a
    # site within this window form one incident: only the first one alerts.
    incident_window_seconds: int = 120

    # In-process loop that delivers queued alert actions with retry.
    action_worker_enabled: bool = True

    # Twilio for SMS and voice-call actions. Empty = those channels disabled.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""

    gcs_bucket: str = "nightwatch-events"
    gcs_project: str = "nightwatch-dev"
    gcs_signed_url_expiry: int = 3600

    firebase_project_id: str = ""

    gupshup_api_key: str = ""
    gupshup_app_name: str = ""
    whatsapp_business_number: str = ""
    sendgrid_api_key: str = ""
    sendgrid_from_email: str = "alerts@nightwatch.ai"

    worker_api_key: str = "change-me-worker-secret"

    dashboard_base_url: str = "https://nightfury-beta.vercel.app"

    # Public URL of the customer-facing frontend, used to build the QR
    # claim_url returned to a device during provisioning
    # (https://app.../connect?claim=<opaque>). Defaults to the local dev
    # frontend port.
    app_public_url: str = "http://localhost:3000"
    # Comma-separated exact origins for additional preview and custom domains.
    cors_extra_origins: str = ""

    @property
    def browser_origins(self) -> list[str]:
        from urllib.parse import urlsplit

        origins = set()
        for raw in (self.app_public_url, self.dashboard_base_url, *self.cors_extra_origins.split(",")):
            url = urlsplit(raw.strip())
            if (url.scheme in {"https", "http"} and url.hostname and "*" not in url.netloc
                    and url.username is None):
                origins.add(f"{url.scheme}://{url.netloc}")
        return sorted(origins)

    # Public GitHub Release (or CDN) prefix containing the cross-compiled
    # agent files. Account-bound installer scripts fetch the platform binary
    # from here and never contain a permanent device credential.
    agent_release_base_url: str = (
        "https://github.com/knight099/nightfury/releases/latest/download"
    )

    # Deprecated: the relay tunnel is gone. Still echoed as relay_url in
    # pairing responses so older agents parse them; leave empty.
    relay_public_url: str = ""

    # HMAC secret for the short-lived view tokens the backend puts in every
    # live-view offer it forwards to an edge box.
    stream_token_secret: str = "change-me-stream-secret"
    stream_token_ttl_seconds: int = 900

    # TURN fallback relay (coturn) for WebRTC live view when a direct P2P
    # connection fails. turn_shared_secret must match coturn's
    # static-auth-secret (see deploy/coturn/turnserver.conf). Empty
    # turn_url disables minting — browsers fall back to STUN-only.
    turn_url: str = ""
    turn_shared_secret: str = ""
    turn_credential_ttl_seconds: int = 600

    super_admin_username: str = "super_nightvision"
    # The super admin belongs to a real organisation of its own, so that
    # "my org" surfaces (settings, sites, cameras, digests) work for them and
    # they have somewhere to put their own test hardware. Cross-org visibility
    # is unaffected: every bypass keys off role == "super_admin", never off
    # org_id being null.
    super_admin_org_name: str = "Nightwatch HQ"
    super_admin_password: str = ""

    access_token_expire_minutes: int = 1440  # 24 hours
    refresh_token_expire_days: int = 7

    # Digest subsystem
    gemini_api_key: str = ""
    # Vertex AI project/location used by the edge-box token broker
    # (/api/edge/gemini-token) — mirrors worker/config.py's fields of the
    # same name so edge boxes target the same Vertex AI project as the
    # cloud worker.
    gemini_vertex_project: str = "gebra-ai"
    gemini_vertex_location: str = "us-central1"
    # OpenAI (ChatGPT) vision, an alternative/fallback to Gemini for frame
    # analysis. Edge boxes never hold this key: they call
    # /api/edge/vision/openai with their device token and the backend makes
    # the call. openai_base_url also accepts any OpenAI-compatible endpoint
    # (Azure OpenAI, a local gateway).
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_vision_model: str = "gpt-4.1-mini"
    openai_timeout_seconds: float = 20.0
    # Per edge box per UTC day. The pipeline's own per-camera cap
    # (GEMINI_DAILY_CAP_PER_CAMERA) applies first; this is the server-side
    # backstop against a misbehaving or stolen box.
    openai_edge_daily_cap_per_agent: int = 5000
    # USD per 1M tokens, [input, output], matched by model-name prefix
    # (longest prefix wins) when storing edge vision usage. Override with a
    # JSON env var VISION_PRICE_PER_MTOK when prices change. A model with no
    # match is stored with cost 0 and its token counts intact.
    vision_price_per_mtok: dict[str, list[float]] = {
        "gemini-2.5-flash-lite": [0.10, 0.40],
        "gemini-2.5-flash": [0.30, 2.50],
        "gemini-2.0-flash": [0.10, 0.40],
        "gpt-4.1-mini": [0.40, 1.60],
        "gpt-4.1-nano": [0.10, 0.40],
        "gpt-4o-mini": [0.15, 0.60],
    }
    ollama_api_key: str = ""
    ollama_base_url: str = "https://ollama.com"
    # qwen3.5 is vision-capable but requires a paid Ollama Cloud plan; gemma4
    # is tagged vision-capable but 500s on every image request as of this
    # writing (verified against the real API, not a local bug). minimax-m3
    # is the confirmed-working, account-accessible vision model.
    ollama_test_camera_model: str = "minimax-m3"
    digest_daily_spend_cap_usd: float = 1.0
    # Per-site daily AI spend cap. 0 disables it (org cap only), which is the
    # single-site default. On an estate this is what stops one busy floor
    # exhausting the whole org's budget and degrading every other floor.
    digest_site_daily_spend_cap_usd: float = 0.0
    digest_on_demand_per_user_hourly_limit: int = 10
    # Charged against the org/site daily AI budget per camera when a setup
    # run is dispatched (10 frames + one structured Gemini call on the box).
    setup_run_cost_per_camera_usd: float = 0.005
    # Channels that wait for Gemini to confirm a non-vision (YOLO) detection;
    # a "no" suppresses them. Comma-separated; empty disables the check.
    alert_verify_channels: str = "call,siren"
    alert_verify_model: str = "gemini-2.5-flash"
    alert_verify_timeout_seconds: float = 8.0
    alert_verify_cost_usd: float = 0.001
    # Starting guesses to tune against pilot data, not validated constants.
    # Cross-camera journeys: how long after an event an adjacent camera's
    # event still counts as the same visitor, and how many cameras one
    # journey may span.
    # Cross-camera re-identification (appearance similarity, opt-in per org).
    # Scores only mean something per descriptor, so each has its own three.
    # Measured on recorded CCTV (agent/pipeline/tools/footage_eval.py, six
    # clips): min = 5% of different-people pairs pass, strong = 1%, rule_out =
    # 95% of same-person pairs clear it (journeys drop a candidate below it).
    reid_window_minutes: int = 60
    reid_min_score: float = 0.83  # stripes-v2, the box's default descriptor
    reid_strong_score: float = 0.86
    reid_rule_out_score: float = 0.35
    # Any "onnx:<file>" descriptor; measured with OpenCV zoo's Youtu re-ID
    # model. Another network needs its own run of footage_eval.
    reid_onnx_min_score: float = 0.68
    reid_onnx_strong_score: float = 0.71
    reid_onnx_rule_out_score: float = 0.30  # 97.6% same-person kept: 0.39 (95%) broke real paths
    journey_window_minutes: int = 10
    journey_max_chain: int = 5
    # Agentic setup: frames sampled per camera and over how long. Travels
    # with each job, so changing it needs no edge-box update.
    setup_frame_count: int = 10
    setup_observe_seconds: int = 180
    digest_max_events_per_window: int = 200
    digest_max_range_days: int = 7

    # Rate limiting
    rate_limit_enabled: bool = True

    # Local ONNX detection for the Test AI page — runs before deciding
    # whether to escalate to Gemini. Same models/approach as worker/, kept
    # as a separate copy since backend and worker are separate deployable
    # services with no shared package today.
    local_detection_enabled: bool = True
    yolo_model_path: str = "models/yolo26n.onnx"
    pose_model_path: str = "models/yolo26n-pose.onnx"
    yolo_input_size: int = 640
    pose_input_size: int = 640
    pose_keypoint_confidence: float = 0.3
    local_detection_fastpath_confidence: float = 0.80

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("redis_url")
    @classmethod
    def _tls_for_managed_redis(cls, v: str) -> str:
        # Upstash only accepts TLS; a plain redis:// URL copied from its
        # console fails to connect.
        if v.startswith("redis://") and ".upstash.io" in v:
            return "rediss://" + v[len("redis://"):]
        return v

    @model_validator(mode="after")
    def _refuse_placeholder_secrets(self) -> "Settings":
        """Refuse to boot outside debug with a placeholder or short secret.

        worker_api_key grants fleet-wide /internal access and secret_key
        protects every session, so a deploy that forgot to set them must
        fail loudly instead of running with values published in the repo.
        """
        bad = self.unsafe_secrets()
        if bad and not _BOOT_DEGRADED:
            raise ValueError(
                "Refusing to start with placeholder or short secrets: "
                + ", ".join(bad)
                + f" (set them to random values of at least {_MIN_SECRET_LEN} "
                "characters, or set DEBUG=true for local development)"
            )
        return self

    def unsafe_secrets(self) -> list[str]:
        """Secrets still at a placeholder or too short (none in debug)."""
        if self.debug:
            return []
        return [
            name.upper()
            for name in _SECRET_FIELDS
            if getattr(self, name).startswith(_PLACEHOLDER_PREFIX)
            or len(getattr(self, name)) < _MIN_SECRET_LEN
        ]


# A deploy that forgot its secrets must not run with values published in the
# repo, but it must not crash on import either: a crashed serverless function
# answers every request (health included) with an opaque platform error and
# says nothing about why. Instead the app boots "misconfigured": app.main
# refuses every route except the health checks with a 503 that names the
# variables to set, so the placeholder secrets are never used for anything.
_BOOT_DEGRADED = False


def _load_settings() -> Settings:
    global _BOOT_DEGRADED
    try:
        return Settings()
    except ValueError as exc:
        if "placeholder or short secrets" not in str(exc):
            raise
    _BOOT_DEGRADED = True
    try:
        return Settings()
    finally:
        _BOOT_DEGRADED = False


settings = _load_settings()
# Names of the secrets that must be set before the API serves anything.
MISCONFIGURED: list[str] = settings.unsafe_secrets()
