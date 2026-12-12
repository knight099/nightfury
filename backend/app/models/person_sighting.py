import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class PersonSighting(Base):
    """One person's appearance descriptor, taken by the edge box from an
    event's frame, for cross-camera re-identification.

    Written only for orgs that turned re-identification on
    (``organizations.settings['reid_enabled']``). The descriptor describes
    clothing colour, brightness and texture of the person's box (no face, no
    biometric template), so it changes when someone changes clothes and
    confuses people dressed alike. Rows die with their event (ON DELETE
    CASCADE), so the org's retention window covers them.
    """

    __tablename__ = "person_sightings"
    __table_args__ = (
        Index("ix_person_sightings_site_time", "org_id", "site_id", "timestamp"),
        Index("ix_person_sightings_event", "event_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sites.id"), nullable=False)
    camera_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("cameras.id"), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("events.id", ondelete="CASCADE"), nullable=False
    )
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    bbox: Mapped[list] = mapped_column(JSONB, nullable=False)
    # Which descriptor produced the vector; only like is compared with like.
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(ARRAY(REAL()), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
