from datetime import datetime

from pydantic import BaseModel, Field


class RiderLocationRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class RiderResponse(BaseModel):
    id: str
    lat: float | None
    lng: float | None
    capacity: int
    active_orders: int
    is_online: bool
    last_seen_at: datetime | None


class NearbyRiderResponse(BaseModel):
    id: str
    lat: float
    lng: float
    distance_m: float
    capacity: int
    active_orders: int
