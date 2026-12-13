"""One-tap response links from alert messages (no login).

GET shows the event and the allowed actions; POST performs one. The token is
the credential: signed, bound to one event and one recipient, 24h expiry.
"""
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.models.camera import Camera
from app.models.event import Event
from app.services import action_dispatcher, event_actions, quick_actions
from app.services.gcs import sign_gcs_url


def _browser_url(uri: str | None) -> str | None:
    """Signed URL, or None when signing is unavailable — never a raw gs:// path."""
    if not uri:
        return None
    signed = sign_gcs_url(uri, expires_in=900)
    return None if signed.startswith("gs://") else signed

router = APIRouter(prefix="/api/quick", tags=["quick-actions"])


class QuickActionRequest(BaseModel):
    action: str  # acknowledge | false_alarm | siren
    output: str | None = None


async def _load(token: str, db: AsyncSession) -> tuple[Event, str]:
    parsed = quick_actions.read_token(token)
    if parsed is None:
        raise HTTPException(status_code=404, detail="Link expired or invalid")
    event_id, recipient = parsed
    event = await db.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Link expired or invalid")
    return event, recipient


async def _view(event: Event, db: AsyncSession) -> dict:
    camera = await db.get(Camera, event.camera_id)
    return {
        "event_id": str(event.id),
        "event_type": event.event_type,
        "severity": event.severity,
        "description": event.description,
        "timestamp": event.timestamp.isoformat(),
        "camera_name": camera.name if camera else None,
        "status": event.status,
        "feedback": event.feedback,
        "snapshot_url": _browser_url(event.snapshot_url),
        "sirens": await event_actions.siren_outputs(db, event.org_id),
    }


@router.get("/{token}")
async def get_quick_action(token: str, db: AsyncSession = Depends(get_db, scope="function")) -> dict:
    event, _ = await _load(token, db)
    return await _view(event, db)


@router.post("/{token}")
async def do_quick_action(
    token: str,
    body: QuickActionRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> dict:
    event, recipient = await _load(token, db)
    via = f"link:{recipient}"
    if body.action == "acknowledge":
        event_actions.acknowledge(event, via=via)
    elif body.action == "false_alarm":
        event_actions.false_alarm(event, via=via)
    elif body.action == "siren":
        allowed = await event_actions.siren_outputs(db, event.org_id)
        if not body.output or body.output not in allowed:
            raise HTTPException(status_code=400, detail="Unknown siren")
        event_actions.sound_siren(db, event, body.output, via=via)
        if settings.action_worker_enabled:
            background.add_task(action_dispatcher.drain_now)
    else:
        raise HTTPException(status_code=400, detail="Unknown action")
    await db.flush()
    return await _view(event, db)
