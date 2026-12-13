import uuid
from datetime import datetime

from pydantic import BaseModel, Field, ConfigDict


class AssistantMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000, pattern=r"\S")
    conversation_id: uuid.UUID | None = None
    current_route: str | None = Field(default=None, max_length=512)


class ProposalResponse(BaseModel):
    id: uuid.UUID
    kind: str
    summary: str
    payload: dict
    status: str
    expires_at: datetime
    risk: str = "low"
    result_id: uuid.UUID | None = None

    model_config = ConfigDict(from_attributes=True)


class AssistantMessageResponse(BaseModel):
    conversation_id: uuid.UUID
    text: str
    proposals: list[ProposalResponse] = []
    navigate: str | None = None
    stopped_early: bool = False


class ApplyProposalResponse(BaseModel):
    status: str
    created_id: uuid.UUID | None = None
