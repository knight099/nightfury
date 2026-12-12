import uuid
from datetime import datetime

from sqlalchemy import Computed, DateTime, Float, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


SEARCH_VECTOR_SQL = (
    "to_tsvector('english', replace(coalesce(event_type, ''), '_', ' ') || ' ' || "
    "coalesce(description, '') || ' ' || coalesce(resolution_note, ''))"
)


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (
        Index("ix_events_org_timestamp", "org_id", text("timestamp DESC")),
        # The shift-handover query — "what is still open here" — is the one a
        # control room runs constantly, and it filters on status before time.
        Index("ix_events_org_status_timestamp", "org_id", "status", text("timestamp DESC")),
        # A box retrying an event it already delivered (response lost, crash
        # before it could mark it sent) must not create a second event.
        Index(
            "uq_events_org_client_event_id", "org_id", "client_event_id",
            unique=True, postgresql_where=text("client_event_id IS NOT NULL"),
        ),
        Index("ix_events_search_vector", "search_vector", postgresql_using="gin"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    camera_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("cameras.id"), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sites.id"), nullable=False)

    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)  # low, medium, high, critical
    description: Mapped[str] = mapped_column(Text, nullable=False)
    bounding_boxes: Mapped[list] = mapped_column(JSONB, default=list)

    snapshot_url: Mapped[str] = mapped_column(Text, nullable=False)
    clip_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    ai_model: Mapped[str] = mapped_column(String(50), default="gemini-2.0-flash")
    ai_response_raw: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # ─── Operational state (was this WORKED?) ──────────────────────────────
    # Deliberately separate from the `feedback` fields below, which answer a
    # different question: "was the detection correct?". A true detection can
    # be unresolved and a false one can be dismissed — collapsing them would
    # make "the AI got it right" indistinguishable from "somebody dealt with
    # it", and a control room needs both.
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="new", server_default="new"
    )  # new, acknowledged, resolved, dismissed
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Gemini's second opinion before a call or siren (alert_verification.py):
    # confirmed / rejected / unverified; null until a channel needed it.
    verification: Mapped[str | None] = mapped_column(String(12), nullable=True)
    verification_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # Full-text search over type + description + operator note, kept by
    # Postgres itself so no write path can forget it.
    search_vector = mapped_column(
        TSVECTOR,
        Computed(SEARCH_VECTOR_SQL, persisted=True),
        nullable=True,
        deferred=True,
    )

    # ─── Detection quality (was this RIGHT?) ───────────────────────────────
    feedback: Mapped[str | None] = mapped_column(String(20), nullable=True)  # approved, rejected, reclassified
    feedback_label: Mapped[str | None] = mapped_column(String(50), nullable=True)
    feedback_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    metadata_extra: Mapped[dict] = mapped_column(JSONB, default=dict)
    # Stable ID the edge box assigns before it first tries to deliver; NULL
    # for events from boxes older than the persist-first outbox.
    client_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    camera = relationship("Camera")
