import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.utils.errors import AppError
from app.utils.security import create_access_token, hash_password

router = APIRouter(prefix="/api/eval", tags=["eval"])


@router.post("/orders/{order_id}/demo-payment")
def complete_demo_payment(order_id: str, db: Session = Depends(get_db)) -> dict:
    if not settings.enable_eval_hooks:
        raise AppError(404, "NOT_FOUND", "Eval hooks are disabled")

    order = db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if order.status == "CANCELLED":
        raise AppError(409, "ORDER_CANCELLED", "A cancelled order cannot be paid")

    now = datetime.now(UTC)
    order.payment_status = "SUCCEEDED"
    order.updated_at = now
    db.commit()
    db.refresh(order)
    return {
        "id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
    }


class EvalLocation(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=200)
    customers: int = Field(default=0, ge=0, le=500)
    near: EvalLocation | None = None
    rider_capacity: int = Field(default=2, ge=1, le=20)


@router.post("/actors")
def create_eval_actors(
    payload: EvalActorsRequest,
    db: Session = Depends(get_db),
) -> dict:
    if not settings.enable_eval_hooks:
        raise AppError(404, "NOT_FOUND", "Eval hooks are disabled")

    now = datetime.now(UTC)
    riders_out: list[dict] = []
    restaurants_out: list[dict] = []
    customers_out: list[dict] = []
    ephemeral_password_hash = hash_password(uuid.uuid4().hex)

    def make_user(role: str) -> User:
        uid = str(uuid.uuid4())
        user = User(
            id=uid,
            email=f"eval-{role}-{uid[:8]}@example.com",
            password_hash=ephemeral_password_hash,
            role=role,
        )
        db.add(user)
        return user

    for i in range(payload.riders):
        user = make_user("rider")
        db.flush()
        lat = payload.near.lat + (i * 0.0001) if payload.near else None
        lng = payload.near.lng + (i * 0.0001) if payload.near else None
        db.add(
            Rider(
                user_id=user.id,
                capacity=payload.rider_capacity,
                lat=lat,
                lng=lng,
                last_seen_at=now if payload.near else None,
            )
        )
        riders_out.append(
            {
                "id": user.id,
                "token": create_access_token(user.id, "rider"),
                "capacity": payload.rider_capacity,
            }
        )

    for _ in range(payload.restaurants):
        user = make_user("restaurant")
        restaurants_out.append(
            {
                "id": user.id,
                "token": create_access_token(user.id, "restaurant"),
            }
        )

    for _ in range(payload.customers):
        user = make_user("customer")
        customers_out.append(
            {
                "id": user.id,
                "token": create_access_token(user.id, "customer"),
            }
        )

    db.commit()
    return {
        "riders": riders_out,
        "restaurants": restaurants_out,
        "customers": customers_out,
    }
