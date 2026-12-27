from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.user import User
from app.schemas.order import CreateOrderRequest
from app.utils.errors import AppError

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def _compute_total(payload: CreateOrderRequest) -> Decimal:
    if payload.total is not None:
        return Decimal(str(payload.total)).quantize(Decimal("0.01"))
    if payload.items:
        total = sum(Decimal(str(item.price)) * item.qty for item in payload.items)
        return total.quantize(Decimal("0.01"))
    raise AppError(400, "INVALID_TOTAL", "Provide either 'total' or 'items' with prices")


def create_order(
    db: Session,
    customer: User,
    payload: CreateOrderRequest,
    idempotency_key: str,
) -> tuple[Order, bool]:
    key = idempotency_key.strip()
    if not key:
        raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")

    existing = db.scalar(
        select(Order).where(
            Order.customer_id == customer.id,
            Order.idempotency_key == key,
        )
    )
    if existing is not None:
        return existing, False

    restaurant = db.get(User, payload.restaurant_id)
    if restaurant is None or restaurant.role != "restaurant":
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant does not exist")

    order = Order(
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        idempotency_key=key,
        status="PLACED",
        payment_status="PENDING",
        total=_compute_total(payload),
        items=[item.model_dump() for item in payload.items],
        restaurant_lat=payload.restaurant_lat,
        restaurant_lng=payload.restaurant_lng,
        dropoff_lat=payload.dropoff_lat,
        dropoff_lng=payload.dropoff_lng,
    )
    db.add(order)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(Order).where(
                Order.customer_id == customer.id,
                Order.idempotency_key == key,
            )
        )
        if existing is not None:
            return existing, False
        raise

    db.refresh(order)
    return order, True


def get_order_for_user(db: Session, order_id: str, user: User) -> Order:
    order = db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if user.role == "admin":
        return order
    if user.role == "customer" and order.customer_id == user.id:
        return order
    if user.role == "restaurant" and order.restaurant_id == user.id:
        return order
    if user.role == "rider" and order.rider_id == user.id:
        return order

    raise AppError(403, "FORBIDDEN", "You do not have access to this order")


def _check_status_permission(order: Order, user: User, new_status: str) -> None:
    if user.role == "admin":
        return

    if new_status in ("ACCEPTED", "READY"):
        if user.role != "restaurant" or order.restaurant_id != user.id:
            raise AppError(403, "FORBIDDEN", "Only the restaurant can set this status")
        return

    if new_status in ("PICKED_UP", "DELIVERED"):
        if user.role != "rider" or order.rider_id != user.id:
            raise AppError(403, "FORBIDDEN", "Only the assigned rider can set this status")
        return

    if new_status == "CANCELLED":
        if user.role == "customer" and order.customer_id == user.id:
            if order.status in ("PLACED", "ACCEPTED"):
                return
            raise AppError(409, "CANNOT_CANCEL", f"Customer cannot cancel when order is {order.status}")
        if user.role == "restaurant" and order.restaurant_id == user.id:
            if order.status in ("PLACED", "ACCEPTED", "READY"):
                return
            raise AppError(409, "CANNOT_CANCEL", f"Restaurant cannot cancel when order is {order.status}")
        raise AppError(403, "FORBIDDEN", "You cannot cancel this order")


def transition_order_status(
    db: Session,
    order_id: str,
    new_status: str,
    user: User,
) -> Order:
    order = db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    _check_status_permission(order, user, new_status)

    if new_status == order.status == "READY":
        return order

    if new_status not in ALLOWED_TRANSITIONS[order.status]:
        raise AppError(
            409,
            "INVALID_STATUS_TRANSITION",
            f"Cannot transition order from {order.status} to {new_status}",
        )

    if new_status == "ACCEPTED" and order.payment_status != "SUCCEEDED":
        raise AppError(
            409,
            "PAYMENT_REQUIRED",
            "Order cannot be accepted before payment succeeds",
        )

    now = datetime.now(UTC)
    order.status = new_status
    order.updated_at = now
    if new_status == "ACCEPTED":
        order.accepted_at = now
    elif new_status == "READY":
        order.ready_at = now
    elif new_status == "PICKED_UP":
        order.picked_up_at = now
    elif new_status == "DELIVERED":
        order.delivered_at = now
    elif new_status == "CANCELLED":
        order.cancelled_at = now

    db.commit()
    db.refresh(order)
    return order
