"""One-tap response links sent inside alert messages.

Every WhatsApp/SMS/email alert carries a link like ``<app>/a/<token>``. The
token is an HMAC-signed, expiring reference to (event, recipient), so the
person who got the alert can Acknowledge, mark False alarm, or Sound siren
without logging in, from any channel, with no provider callback setup.

Opening the link only *shows* the choices (chat apps prefetch links); the
action happens on an explicit POST from that page.
"""
import base64
import hashlib
import hmac
import json
import time
import uuid

from app.config import settings

TOKEN_TTL_SECONDS = 24 * 3600
_DOMAIN = b"nightwatch-quick-action-v1:"


def _key() -> bytes:
    # Domain-separated from every other use of SECRET_KEY.
    return hmac.new(settings.secret_key.encode(), _DOMAIN, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(event_id: uuid.UUID, recipient: str, now: float | None = None) -> str:
    exp = int((now or time.time()) + TOKEN_TTL_SECONDS)
    body = _b64(json.dumps({"e": str(event_id), "r": recipient, "x": exp}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest()[:16])
    return f"{body}.{sig}"


def read_token(token: str, now: float | None = None) -> tuple[uuid.UUID, str] | None:
    """Return (event_id, recipient) for a valid unexpired token, else None."""
    try:
        body, sig = token.split(".", 1)
        expected = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest()[:16])
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(_unb64(body))
        if int(data["x"]) < (now or time.time()):
            return None
        return uuid.UUID(data["e"]), str(data["r"])
    except Exception:  # noqa: BLE001 — any malformed token is simply invalid
        return None


def link(event_id: uuid.UUID, recipient: str) -> str:
    return f"{settings.app_public_url.rstrip('/')}/a/{make_token(event_id, recipient)}"
