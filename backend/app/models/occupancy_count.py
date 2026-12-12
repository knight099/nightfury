import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class OccupancyCount(Base):
    """One heartbeat's worth of people-in-zone counts for one camera zone.

    The box counts YOLO person detections inside each detection zone (and the
    whole frame, zone ``"_frame"``) on every sampled frame and reports the
    peak and mean since the previous heartbeat. Rows are only written when
    someone was seen, so a missing bucket means zero.

    ESTIMATES, like footfall: overlapping people merge into one box, so dense
    crowds read low, and only sampled frames are counted.
    """

    __tablename__ = "occupancy_counts"
    __table_args__ = (
        Index("ix_occupancy_org_bucket", "org_id", "bucket_at"),
        Index("ix_occupancy_camera_bucket", "camera_id", "bucket_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("organizations.id"), nullable=False)
    site_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("sites.id"), nullable=False)
    camera_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("cameras.id"), nullable=False)

    zone_name: Mapped[str] = mapped_column(String(100), nullable=False)
    bucket_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    peak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mean: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    samples: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
