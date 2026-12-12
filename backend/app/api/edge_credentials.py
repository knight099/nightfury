"""Edge box Gemini/Vertex AI short-lived token broker.

Edge boxes (paired agents) call this endpoint to obtain a short-lived Vertex
AI access token minted server-side, so they never hold a long-lived static
Gemini/Vertex credential on hardware that could be physically stolen.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.config import settings
from app.core.dependencies import get_agent_from_token
from app.models.agent import Agent
from app.services import openai_vision
from app.services.gemini_broker import GeminiBrokerUnavailable, mint_vertex_token

router = APIRouter(prefix="/api/edge", tags=["edge"])


class GeminiTokenResponse(BaseModel):
    """Short-lived Vertex AI access token + the project/location to target."""
    access_token: str
    expires_at: str
    vertex_project: str
    vertex_location: str


@router.post("/gemini-token", response_model=GeminiTokenResponse)
async def get_gemini_token(
    agent: Agent = Depends(get_agent_from_token),
) -> GeminiTokenResponse:
    """Mint a fresh ~30-minute Vertex AI access token for a paired edge box.

    A new token is minted on every call — never cached/reused across agents.

    Returns 503 when the broker can't mint a token in this environment (no
    ADC configured, ambient identity isn't a service account, or the
    self-impersonation IAM binding is missing) rather than surfacing an
    unhandled 500.
    """
    try:
        token, expires_at = mint_vertex_token(ttl_seconds=1800)
    except GeminiBrokerUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="Gemini token broker unavailable"
        ) from exc
    return GeminiTokenResponse(
        access_token=token,
        expires_at=expires_at.isoformat(),
        vertex_project=settings.gemini_vertex_project,
        vertex_location=settings.gemini_vertex_location,
    )


class OpenAIVisionRequest(BaseModel):
    prompt: str
    images: list[str]  # base64 JPEG
    json_mode: bool = True


class OpenAIVisionResponse(BaseModel):
    text: str
    model: str
    usage: dict = {}


@router.post("/vision/openai", response_model=OpenAIVisionResponse)
async def openai_vision_call(
    body: OpenAIVisionRequest,
    agent: Agent = Depends(get_agent_from_token),
) -> OpenAIVisionResponse:
    """Run one OpenAI vision call for a paired edge box.

    The OpenAI key never leaves the backend (OpenAI has no short-lived token
    equivalent to the Vertex broker above). 503 when no key is configured so
    the pipeline falls back to Gemini; 429 when the box's daily allowance is
    spent.
    """
    if len(body.prompt) > openai_vision.MAX_PROMPT_CHARS:
        raise HTTPException(status_code=400, detail="prompt too long")
    try:
        images = openai_vision.decode_images(body.images)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not settings.openai_api_key:
        raise HTTPException(status_code=503, detail="OpenAI vision not configured")
    try:
        await openai_vision.charge_agent(str(agent.id))
    except openai_vision.OpenAIQuotaExceeded as exc:
        raise HTTPException(status_code=429, detail="daily OpenAI vision allowance used") from exc
    try:
        text, usage = await openai_vision.complete(body.prompt, images, body.json_mode)
    except openai_vision.OpenAIUnavailable as exc:
        raise HTTPException(status_code=503, detail="OpenAI vision unavailable") from exc
    return OpenAIVisionResponse(text=text, model=settings.openai_vision_model, usage=usage)
