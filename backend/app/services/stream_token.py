import hashlib
import hmac
import time

from app.config import settings


def _sign(camera_id: str, expires_at: int) -> str:
    msg = f"{camera_id}:{expires_at}".encode()
    return hmac.new(settings.stream_token_secret.encode(), msg, hashlib.sha256).hexdigest()


def sign_stream_token(camera_id: str, ttl_seconds: int | None = None) -> tuple[str, int]:
    """Generate a short-lived stream token for a camera.

    Returns (token, expires_at_unix).
    """
    expires_at = int(time.time()) + (ttl_seconds or settings.stream_token_ttl_seconds)
    sig = _sign(camera_id, expires_at)
    return f"{expires_at}.{sig}", expires_at
