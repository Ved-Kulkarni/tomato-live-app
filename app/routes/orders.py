import logging

from fastapi import APIRouter, Depends, Header, Query, Response, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User
from app.schemas.order import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.services.auth import get_current_user, require_role
from app.services.orders import create_order, get_order_for_user, transition_order_status
from app.services.tracking import (
    build_tracking_snapshot,
    publish_order_event,
    stream_order_tracking,
)
from app.utils.errors import AppError
from app.workers.queue import enqueue_dispatch

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/orders", tags=["orders"])


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
def create_order_endpoint(
    payload: CreateOrderRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_role("customer", "admin")),
    db: Session = Depends(get_db),
) -> OrderResponse:
    if not idempotency_key:
        raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")

    order, created = create_order(db, current_user, payload, idempotency_key)
    if not created:
        response.status_code = status.HTTP_200_OK
    return OrderResponse.model_validate(order)


@router.get("/{order_id}", response_model=OrderResponse)
def get_order_endpoint(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderResponse:
    order = get_order_for_user(db, order_id, current_user)
    return OrderResponse.model_validate(order)


@router.get("/{order_id}/track")
async def track_order_endpoint(
    order_id: str,
    max_events: int | None = Query(default=None, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    order = get_order_for_user(db, order_id, current_user)
    snapshot = build_tracking_snapshot(db, order)
    return StreamingResponse(
        stream_order_tracking(snapshot, order.id, max_events=max_events),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/{order_id}/status", response_model=OrderResponse)
def update_order_status_endpoint(
    order_id: str,
    payload: UpdateOrderStatusRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderResponse:
    order = transition_order_status(db, order_id, payload.status, current_user)
    publish_order_event(order.id, build_tracking_snapshot(db, order))
    if order.status == "READY":
        try:
            enqueue_dispatch(order.id)
        except RedisError as exc:
            logger.exception("Failed to enqueue dispatch job for order %s", order.id)
            raise AppError(
                503,
                "DISPATCH_QUEUE_UNAVAILABLE",
                "Dispatch queue unavailable; retry the READY status request",
            ) from exc
    return OrderResponse.model_validate(order)
