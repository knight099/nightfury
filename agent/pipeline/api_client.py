import logging

import httpx

from config import config

logger = logging.getLogger(__name__)

PROTOCOL_HEADER = "X-Nightwatch-Protocol"
PROTOCOL_VERSION = "1"
EVENT_SCHEMA_VERSION = 1


class ApiClient:
    """HTTP client for communicating with the Nightwatch backend API."""

    def __init__(self):
        self.base_url = config.backend_url
        auth_header = (
            {"Authorization": f"Bearer {config.device_token}"}
            if config.device_token
            else {"X-Worker-Key": config.worker_api_key}
        )
        self.headers = {
            **auth_header,
            "Content-Type": "application/json",
            # Edge wire-protocol version; keep in step with the Go agent
            # (internal/protocol) and backend core/edge_protocol.py.
            PROTOCOL_HEADER: PROTOCOL_VERSION,
        }
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=self.headers,
            timeout=15.0,
        )
        # Assignment ETag + last known set, so an unchanged placement answers
        # 304 and the reconcile diff sees "no change" rather than "empty".
        self._assignments_etag: str | None = None
        self._assignments_cache: list[dict] = []
        # Task-agent plans placed on this box (last assignments answer).
        self.agent_plans: list[dict] = []


    async def post_event(self, event_data: dict) -> str:
        """POST one event. Returns "sent", "rejected" (4xx: will never succeed)
        or "retry" (network error / 5xx). The caller owns persistence: events
        live in the edge outbox until this returns "sent" or "rejected"."""
        try:
            resp = await self.client.post("/internal/events", json=event_data)
        except Exception as e:
            logger.warning(f"Event post error: {e}")
            return "retry"
        if resp.status_code in (200, 201):
            return "sent"
        # 426: one side needs an upgrade; keep the event until it happens.
        if 400 <= resp.status_code < 500 and resp.status_code not in (401, 403, 408, 426, 429):
            logger.warning(
                f"Event post rejected ({resp.status_code}), dropping: {resp.text[:200]}"
            )
            return "rejected"
        logger.warning(f"Event post failed ({resp.status_code}): {resp.text[:200]}")
        return "retry"

    async def send_agent_heartbeat(
        self,
        cameras: list[dict],
        capacity_cameras: int,
        capacity_source: str,
        load_state: str,
        load_reason: str | None,
        rejected_cameras: list[str],
        event_backlog: dict | None = None,
        system: dict | None = None,
        agents: list[dict] | None = None,
    ) -> bool:
        """Send ONE heartbeat covering every camera on this box.

        Replaces the per-camera post, which cost one HTTP request and one row
        update per camera per round. Also carries the box's self-reported
        capacity, which is what the backend's placement reconciler bounds
        assignments by.
        """
        payload = {
            "worker_id": config.worker_id,
            "cameras": cameras,
            "capacity_cameras": capacity_cameras,
            "capacity_source": capacity_source,
            "load_state": load_state,
            "load_reason": load_reason,
            "rejected_cameras": rejected_cameras,
        }
        if event_backlog is not None:
            payload["event_backlog"] = event_backlog
        if system is not None:
            payload["system"] = system
        if agents:
            payload["agents"] = agents
        return await self._post_heartbeat(payload)

    async def _post_heartbeat(self, payload: dict) -> bool:
        try:
            resp = await self.client.post("/internal/heartbeat", json=payload)
            return resp.status_code == 200
        except Exception as e:
            logger.debug(f"Heartbeat failed: {e}")
            return False

    async def get_assignments(self) -> list[dict] | None:
        """Get this agent's camera assignments from the backend.

        Returns the list of assignment dicts on success, or None if the
        backend was unreachable / returned a non-200 response. Callers should
        treat None as a transient failure (do not reconcile this tick).

        Uses If-None-Match so an unchanged assignment set costs a 304 rather
        than a full payload — the backend bumps the ETag only when the
        placement reconciler actually moves something. A 304 is reported as
        "no change" by returning the last known set, so the caller's diff is a
        no-op rather than a spurious "stop everything".
        """
        headers = {"If-None-Match": self._assignments_etag} if self._assignments_etag else {}
        try:
            resp = await self.client.get("/internal/assignments", headers=headers)
            if resp.status_code == 304:
                return self._assignments_cache
            if resp.status_code != 200:
                logger.warning(f"assignments fetch failed: {resp.status_code}")
                return None
            self._assignments_etag = resp.headers.get("ETag")
            body = resp.json()
            self._assignments_cache = body.get("assignments", [])
            self.agent_plans = body.get("agents", []) or []
            return self._assignments_cache
        except Exception as e:
            logger.warning(f"assignments fetch error: {e}")
            return None

    async def get_setup_jobs(self) -> list[dict]:
        """Drain camera-setup jobs for this box. Empty list on any failure."""
        try:
            resp = await self.client.get("/api/agents/me/setup-jobs")
            if resp.status_code != 200:
                return []
            return resp.json().get("jobs", [])
        except Exception as e:
            logger.debug(f"setup jobs fetch failed: {e}")
            return []

    async def post_setup_result(self, camera_id: str, payload: dict) -> bool:
        try:
            resp = await self.client.post(
                f"/api/agents/me/setup-jobs/{camera_id}", json=payload
            )
            return resp.status_code in (200, 204)
        except Exception as e:
            logger.warning(f"setup result post failed for {camera_id}: {e}")
            return False

    async def close(self):
        await self.client.aclose()
