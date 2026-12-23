from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.offer import DispatchOffer
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.services.riders import ACTIVE_ORDER_STATUSES, find_nearby_riders
from app.utils.errors import AppError

OFFER_TIMEOUT_SECONDS = 30
DISPATCH_RADIUS_METERS = 5000.0


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _is_postgresql(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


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
        limit=1,
        exclude_rider_ids=already_offered,
    )
    if not nearby:
        return None

    chosen_rider, _distance_m, _active = nearby[0]
    offer = DispatchOffer(
        order_id=order.id,
        rider_id=chosen_rider.user_id,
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

    if offer.status != "PENDING":
        raise AppError(409, "OFFER_NOT_PENDING", f"Offer is already {offer.status}")

    now = datetime.now(UTC)
    if _as_utc(offer.expires_at) <= now:
        offer.status = "EXPIRED"
        offer.responded_at = now
        db.commit()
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
