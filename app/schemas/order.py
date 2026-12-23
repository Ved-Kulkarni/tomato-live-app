from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

OrderStatus = Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
PaymentStatus = Literal["PENDING", "SUCCEEDED", "FAILED"]


class OrderItem(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    qty: int = Field(default=1, ge=1, le=50)
    price: float = Field(ge=0)


class CreateOrderRequest(BaseModel):
    restaurant_id: str = Field(min_length=1)
    total: float | None = Field(default=None, ge=0)
    items: list[OrderItem] = Field(default_factory=list)
    restaurant_lat: float | None = Field(default=None, ge=-90, le=90)
    restaurant_lng: float | None = Field(default=None, ge=-180, le=180)
    dropoff_lat: float | None = Field(default=None, ge=-90, le=90)
    dropoff_lng: float | None = Field(default=None, ge=-180, le=180)


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    restaurant_id: str
    rider_id: str | None
    status: OrderStatus
    payment_status: PaymentStatus
    total: float
    items: list
    restaurant_lat: float | None
    restaurant_lng: float | None
    dropoff_lat: float | None
    dropoff_lng: float | None
    created_at: datetime
    updated_at: datetime
    accepted_at: datetime | None
    ready_at: datetime | None
    picked_up_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None
