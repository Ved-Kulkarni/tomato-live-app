from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.utils.errors import AppError
from app.utils.geo import haversine_meters

RIDER_OFFLINE_SECONDS = 60
ACTIVE_ORDER_STATUSES = ("ACCEPTED", "READY", "PICKED_UP")


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def is_rider_online(rider: Rider, now: datetime | None = None) -> bool:
    if rider.last_seen_at is None:
        return False
    ref = now or datetime.now(UTC)
    return (ref - _as_utc(rider.last_seen_at)) <= timedelta(seconds=RIDER_OFFLINE_SECONDS)


def get_active_order_count(db: Session, rider_id: str) -> int:
    count = db.scalar(
        select(func.count(Order.id)).where(
            Order.rider_id == rider_id,
            Order.status.in_(ACTIVE_ORDER_STATUSES),
        )
    )
    return int(count or 0)


def ensure_rider_profile(db: Session, user_id: str, capacity: int = 2) -> Rider:
    rider = db.get(Rider, user_id)
    if rider is None:
        rider = Rider(user_id=user_id, capacity=capacity)
        db.add(rider)
        db.commit()
        db.refresh(rider)
    return rider


def update_rider_location(
    db: Session,
    rider_id: str,
    lat: float,
    lng: float,
    current_user: User,
) -> Rider:
    if current_user.role != "admin" and current_user.id != rider_id:
        raise AppError(403, "FORBIDDEN", "You can only update your own location")

    user = db.get(User, rider_id)
    if user is None or user.role != "rider":
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found")

    rider = db.get(Rider, rider_id)
    if rider is None:
        rider = Rider(user_id=rider_id, capacity=2)
        db.add(rider)

    # Update in place so high-frequency 5s pings don't bloat the table.
    rider.lat = lat
    rider.lng = lng
    rider.last_seen_at = datetime.now(UTC)
    db.commit()
    db.refresh(rider)
    return rider


def find_nearby_riders(
    db: Session,
    lat: float,
    lng: float,
    radius_meters: float = 5000.0,
    limit: int = 10,
    exclude_rider_ids: set[str] | None = None,
) -> list[tuple[Rider, float, int]]:
    now = datetime.now(UTC)
    cutoff = now - timedelta(seconds=RIDER_OFFLINE_SECONDS)
    excluded = exclude_rider_ids or set()
    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"

    if dialect == "postgresql":
        # Real PostGIS geospatial query backed by a GiST index on geography(Point, 4326).
        query = text(
            """
            SELECT
                r.user_id,
                ST_Distance(
                    ST_SetSRID(ST_MakePoint(r.lng, r.lat), 4326)::geography,
                    ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography
                ) AS distance_m,
                COUNT(o.id) AS active_orders
            FROM riders r
            LEFT JOIN orders o
                ON o.rider_id = r.user_id
                AND o.status IN ('ACCEPTED', 'READY', 'PICKED_UP')
            WHERE r.lat IS NOT NULL
              AND r.lng IS NOT NULL
              AND r.last_seen_at >= :cutoff
              AND ST_DWithin(
                  ST_SetSRID(ST_MakePoint(r.lng, r.lat), 4326)::geography,
                  ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography,
                  :radius_m
              )
            GROUP BY r.user_id, r.lat, r.lng, r.capacity
            HAVING COUNT(o.id) < r.capacity
            ORDER BY distance_m ASC
            LIMIT :limit
            """
        )
        rows = db.execute(
            query,
            {
                "lat": lat,
                "lng": lng,
                "cutoff": cutoff,
                "radius_m": radius_meters,
                "limit": limit + len(excluded),
            },
        ).all()

        results: list[tuple[Rider, float, int]] = []
        for user_id, distance_m, active_orders in rows:
            if user_id in excluded:
                continue
            rider = db.get(Rider, user_id)
            if rider is not None:
                results.append((rider, round(float(distance_m), 1), int(active_orders)))
            if len(results) >= limit:
                break
        return results

    # Fallback for SQLite unit tests (same semantics: online, within radius, free capacity).
    riders = db.scalars(
        select(Rider).where(Rider.lat.is_not(None), Rider.lng.is_not(None))
    ).all()
    candidates: list[tuple[Rider, float, int]] = []
    for rider in riders:
        if rider.user_id in excluded:
            continue
        if not is_rider_online(rider, now=now):
            continue
        dist = haversine_meters(lat, lng, rider.lat, rider.lng)
        if dist > radius_meters:
            continue
        active = get_active_order_count(db, rider.user_id)
        if active >= rider.capacity:
            continue
        candidates.append((rider, round(dist, 1), active))

    candidates.sort(key=lambda item: item[1])
    return candidates[:limit]
