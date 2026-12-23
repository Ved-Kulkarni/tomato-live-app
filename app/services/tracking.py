import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import redis.asyncio as aioredis
from redis import Redis
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models.order import Order
from app.models.rider import Rider
from app.services.riders import ACTIVE_ORDER_STATUSES
from app.utils.geo import estimate_eta_seconds, haversine_meters

logger = logging.getLogger(__name__)
TERMINAL_ORDER_STATUSES = ("DELIVERED", "CANCELLED")


def _channel_name(order_id: str) -> str:
    return f"order_track:{order_id}"


def compute_order_eta_seconds(order: Order, rider: Rider | None) -> int | None:
    if order.status in TERMINAL_ORDER_STATUSES:
        return 0
    if rider is None or rider.lat is None or rider.lng is None:
        return None

    # Distance-based estimate using assumed 25 km/h city speed (not live traffic navigation).
    if order.status == "PICKED_UP":
        if order.dropoff_lat is not None and order.dropoff_lng is not None:
            dist = haversine_meters(rider.lat, rider.lng, order.dropoff_lat, order.dropoff_lng)
            return estimate_eta_seconds(dist)
        return None

    if order.status in ("ACCEPTED", "READY"):
        total_dist = 0.0
        has_leg = False
        if order.restaurant_lat is not None and order.restaurant_lng is not None:
            total_dist += haversine_meters(
                rider.lat, rider.lng, order.restaurant_lat, order.restaurant_lng
            )
            has_leg = True
            if order.dropoff_lat is not None and order.dropoff_lng is not None:
                total_dist += haversine_meters(
                    order.restaurant_lat, order.restaurant_lng, order.dropoff_lat, order.dropoff_lng
                )
        if has_leg:
            return estimate_eta_seconds(total_dist)

    return None


def build_tracking_snapshot(db: Session, order: Order) -> dict:
    rider = db.get(Rider, order.rider_id) if order.rider_id else None
    rider_location = None
    if rider is not None and rider.lat is not None and rider.lng is not None:
        rider_location = {"lat": rider.lat, "lng": rider.lng}

    return {
        "order_id": order.id,
        "status": order.status,
        "rider_id": order.rider_id,
        "rider_location": rider_location,
        "eta_seconds": compute_order_eta_seconds(order, rider),
        "eta_basis": "estimated_straight_line_25kmh",
        "timestamp": datetime.now(UTC).isoformat(),
    }


def publish_order_event(order_id: str, payload: dict) -> None:
    try:
        client = Redis.from_url(settings.redis_url, socket_connect_timeout=1)
        client.publish(_channel_name(order_id), json.dumps(payload))
    except Exception:
        logger.warning("Redis publish skipped for order %s (Redis unavailable)", order_id)


def publish_rider_location_to_active_orders(db: Session, rider_id: str) -> None:
    orders = db.scalars(
        select(Order).where(
            Order.rider_id == rider_id,
            Order.status.in_(ACTIVE_ORDER_STATUSES),
        )
    ).all()
    for order in orders:
        publish_order_event(order.id, build_tracking_snapshot(db, order))


def format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def stream_order_tracking(
    initial_snapshot: dict,
    order_id: str,
    max_events: int | None = None,
) -> AsyncGenerator[str, None]:
    sent = 0
    yield format_sse("update", initial_snapshot)
    sent += 1

    if initial_snapshot["status"] in TERMINAL_ORDER_STATUSES:
        return
    if max_events is not None and sent >= max_events:
        return

    pubsub = None
    redis_client = None
    try:
        redis_client = aioredis.from_url(settings.redis_url, socket_connect_timeout=1)
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(_channel_name(order_id))

        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message and message.get("type") == "message":
                data = json.loads(message["data"])
                yield format_sse("update", data)
                sent += 1
                if data.get("status") in TERMINAL_ORDER_STATUSES:
                    return
                if max_events is not None and sent >= max_events:
                    return
            else:
                await asyncio.sleep(0.2)
    except Exception:
        logger.warning("Redis Pub/Sub unavailable for SSE stream of order %s", order_id)
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(_channel_name(order_id))
                await pubsub.aclose()
            except Exception:
                pass
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass
