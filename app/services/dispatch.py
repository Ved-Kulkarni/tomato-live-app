from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.offer import DispatchOffer
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.services.riders import (
    ACTIVE_ORDER_STATUSES,
    find_nearby_riders,
    get_active_order_count,
    is_rider_online,
)
from app.utils.geo import haversine_meters
from app.utils.errors import AppError

OFFER_TIMEOUT_SECONDS = 30
DISPATCH_RADIUS_METERS = 5000.0
ROUTE_BATCH_RADIUS_METERS = 1000.0


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_postgresql(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def _route_batch_rider_ids(db: Session, order: Order, now: datetime) -> set[str]:
    if (
        order.dropoff_lat is None
        or order.dropoff_lng is None
    ):
        return set()

    route_orders = db.scalars(
        select(Order).where(
            Order.id != order.id,
            Order.restaurant_id == order.restaurant_id,
            Order.status == "READY",
            Order.dropoff_lat.is_not(None),
            Order.dropoff_lng.is_not(None),
        )
    ).all()
    compatible_order_ids: list[str] = []
    rider_ids: set[str] = set()
    for route_order in route_orders:
        if route_order.dropoff_lat is None or route_order.dropoff_lng is None:
            continue
        if (
            haversine_meters(
                order.dropoff_lat,
                order.dropoff_lng,
                route_order.dropoff_lat,
                route_order.dropoff_lng,
            )
            <= ROUTE_BATCH_RADIUS_METERS
        ):
            compatible_order_ids.append(route_order.id)
            if route_order.rider_id is not None:
                rider_ids.add(route_order.rider_id)

    if compatible_order_ids:
        rider_ids.update(
            db.scalars(
                select(DispatchOffer.rider_id).where(
                    DispatchOffer.order_id.in_(compatible_order_ids),
                    DispatchOffer.status == "PENDING",
                    DispatchOffer.expires_at > now,
                )
            ).all()
        )
    return rider_ids


def get_pending_offers_for_rider(
    db: Session, rider_id: str, current_user: User
) -> list[DispatchOffer]:
    if current_user.role != "admin" and current_user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "You can only view your own offers")

    now = datetime.now(UTC)
    offers = db.scalars(
        select(DispatchOffer)
        .where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status == "PENDING",
            DispatchOffer.expires_at > now,
        )
        .order_by(DispatchOffer.created_at.asc())
    ).all()
    return list(offers)


def dispatch_order(
    db: Session,
    order_id: str,
    radius_meters: float = DISPATCH_RADIUS_METERS,
) -> DispatchOffer | None:
    """Select the nearest eligible rider and create a 30s offer. Safe under duplicate jobs."""
    stmt = select(Order).where(Order.id == order_id)
    if _is_postgresql(db):
        stmt = stmt.with_for_update()

    order = db.scalar(stmt)
    if order is None or order.status != "READY" or order.rider_id is not None:
        return None

    now = datetime.now(UTC)

    # Idempotency guard: if an active non-expired offer already exists, don't create another.
    active_offer = db.scalar(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.status == "PENDING",
            DispatchOffer.expires_at > now,
        )
    )
    if active_offer is not None:
        return active_offer

    if order.restaurant_lat is None or order.restaurant_lng is None:
        return None

    already_offered = set(
        db.scalars(
            select(DispatchOffer.rider_id).where(DispatchOffer.order_id == order_id)
        ).all()
    )

    nearby = find_nearby_riders(
        db,
        order.restaurant_lat,
        order.restaurant_lng,
        radius_meters=radius_meters,
        limit=500,
        exclude_rider_ids=already_offered,
    )
    ready_demand = int(
        db.scalar(select(func.count(Order.id)).where(Order.status == "READY")) or 0
    )
    nearby_capacity = sum(candidate.capacity for candidate, _, _ in nearby)
    if ready_demand > nearby_capacity:
        batch_rider_ids = _route_batch_rider_ids(db, order, now)
        preferred_rider_id: str | None = None
        for candidate, _, _ in nearby:
            if candidate.user_id not in batch_rider_ids:
                continue
            active_orders = get_active_order_count(db, candidate.user_id)
            pending_offers = int(
                db.scalar(
                    select(func.count(DispatchOffer.id)).where(
                        DispatchOffer.rider_id == candidate.user_id,
                        DispatchOffer.status == "PENDING",
                        DispatchOffer.expires_at > now,
                    )
                )
                or 0
            )
            if active_orders + pending_offers == 1:
                preferred_rider_id = candidate.user_id
                break
        if preferred_rider_id is not None:
            nearby = sorted(
                nearby,
                key=lambda item: (item[0].user_id != preferred_rider_id, item[1]),
            )

    for candidate, _, _ in nearby:
        rider_stmt = select(Rider).where(Rider.user_id == candidate.user_id)
        if _is_postgresql(db):
            rider_stmt = rider_stmt.with_for_update()
        rider = db.scalar(rider_stmt)
        if rider is None or not is_rider_online(rider, now=now):
            continue

        active_orders = get_active_order_count(db, rider.user_id)
        pending_offers = int(
            db.scalar(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.rider_id == rider.user_id,
                    DispatchOffer.status == "PENDING",
                    DispatchOffer.expires_at > now,
                )
            )
            or 0
        )
        if active_orders + pending_offers >= rider.capacity:
            continue

        offer = DispatchOffer(
            order_id=order.id,
            rider_id=rider.user_id,
            status="PENDING",
            created_at=now,
            expires_at=now + timedelta(seconds=OFFER_TIMEOUT_SECONDS),
        )
        db.add(offer)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None

        db.refresh(offer)
        return offer

    return None


def expire_offer(db: Session, offer_id: str) -> str | None:
    """Mark a timed-out PENDING offer EXPIRED. Returns order_id if it should be re-dispatched."""
    stmt = select(DispatchOffer).where(DispatchOffer.id == offer_id)
    if _is_postgresql(db):
        stmt = stmt.with_for_update()

    offer = db.scalar(stmt)
    if offer is None or offer.status != "PENDING":
        return None

    now = datetime.now(UTC)
    if _as_utc(offer.expires_at) > now:
        return None

    offer.status = "EXPIRED"
    offer.responded_at = now
    db.commit()
    return offer.order_id


def accept_offer(
    db: Session,
    rider_id: str,
    offer_id: str,
    current_user: User,
) -> DispatchOffer:
    """Atomically accept an offer with row locks preventing double assignment and over-capacity."""
    if current_user.role != "admin" and current_user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "You can only accept your own offers")

    offer = db.get(DispatchOffer, offer_id)
    if offer is None or offer.rider_id != rider_id:
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found")

    # Lock order consistently (Order -> Offer -> Rider) to prevent deadlocks.
    order_stmt = select(Order).where(Order.id == offer.order_id)
    offer_stmt = select(DispatchOffer).where(DispatchOffer.id == offer_id)
    rider_stmt = select(Rider).where(Rider.user_id == rider_id)
    if _is_postgresql(db):
        order_stmt = order_stmt.with_for_update()
        offer_stmt = offer_stmt.with_for_update()
        rider_stmt = rider_stmt.with_for_update()

    order = db.scalar(order_stmt)
    offer = db.scalar(offer_stmt)
    rider = db.scalar(rider_stmt)

    if order is None or offer is None or rider is None:
        raise AppError(404, "OFFER_NOT_FOUND", "Offer or order not found")

    if offer.status == "EXPIRED":
        raise AppError(409, "OFFER_EXPIRED", "Offer has expired")
    if offer.status != "PENDING":
        raise AppError(409, "OFFER_NOT_PENDING", f"Offer is already {offer.status}")

    now = datetime.now(UTC)
    if _as_utc(offer.expires_at) <= now:
        # Leave expiration to the scheduled worker, which also dispatches the next rider.
        raise AppError(409, "OFFER_EXPIRED", "Offer has expired")

    if order.status != "READY" or order.rider_id is not None:
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order is no longer available")

    active_orders = int(
        db.scalar(
            select(func.count(Order.id)).where(
                Order.rider_id == rider_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
        )
        or 0
    )
    if active_orders >= rider.capacity:
        raise AppError(409, "RIDER_AT_CAPACITY", "Rider has reached maximum capacity")

    offer.status = "ACCEPTED"
    offer.responded_at = now
    order.rider_id = rider_id
    order.updated_at = now

    # Expire any other pending offers for this same order.
    db.execute(
        update(DispatchOffer)
        .where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.id != offer.id,
            DispatchOffer.status == "PENDING",
        )
        .values(status="EXPIRED", responded_at=now)
    )

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order was already assigned")

    db.refresh(offer)
    return offer
