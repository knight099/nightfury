import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class EdgeAIUsage(Base):
    """Vision-model usage reported by an edge box for one camera, one heartbeat.

    Token counts are what the provider returned (Gemini usage_metadata,
    OpenAI usage), not estimates. ``cost_usd`` is computed at write time from
    ``settings.vision_price_per_mtok`` so a later price change does not
    rewrite history. Raw buckets, like footfall: a duplicated or dropped
    heartbeat affects one interval, never a running total.
    """

    __tablename__ = "edge_ai_usage"
    __table_args__ = (
        Index("ix_edge_ai_usage_org_bucket", "org_id", "bucket_at"),
        Index("ix_edge_ai_usage_camera_bucket", "camera_id", "bucket_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sites.id"), nullable=False)
    camera_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("cameras.id"), nullable=False)

    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    bucket_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
