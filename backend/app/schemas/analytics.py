from pydantic import BaseModel


class DayTypeCount(BaseModel):
    day: str
    event_type: str
    count: int


class HourCount(BaseModel):
    hour: int
    count: int


class CameraCount(BaseModel):
    camera_id: str
    camera_name: str
    count: int


class DayReview(BaseModel):
    day: str
    reviewed: int
    rejected: int


class DayFootfall(BaseModel):
    day: str
    count_in: int
    count_out: int


class DayOccupancy(BaseModel):
    day: str
    peak: int


class AnalyticsResponse(BaseModel):
    days: int
    timezone: str
    total_events: int
    by_day: list[DayTypeCount]
    by_hour: list[HourCount]
    by_severity: dict[str, int]
    top_cameras: list[CameraCount]
    review: list[DayReview]
    footfall: list[DayFootfall]
    occupancy: list[DayOccupancy]
    # Footfall and occupancy come from tracking/counting without
    # re-identification: trends, not exact totals.
    estimate_caveat: str
