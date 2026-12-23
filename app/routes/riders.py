from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.order import Order
from app.models.user import User
from app.schemas.offer import AcceptOfferResponse, RiderOfferItem, RiderOffersResponse
from app.schemas.rider import NearbyRiderResponse, RiderLocationRequest, RiderResponse
from app.services.auth import get_current_user, require_role
from app.services.dispatch import accept_offer, get_pending_offers_for_rider
from app.services.riders import (
    find_nearby_riders,
    get_active_order_count,
    is_rider_online,
    update_rider_location,
)
from app.services.tracking import (
    build_tracking_snapshot,
    publish_order_event,
    publish_rider_location_to_active_orders,
)

router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
def list_rider_offers(
    rider_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RiderOffersResponse:
    offers = get_pending_offers_for_rider(db, rider_id, current_user)
    return RiderOffersResponse(
        offers=[RiderOfferItem(offer_id=o.id, order_id=o.order_id) for o in offers]
    )


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=AcceptOfferResponse)
def accept_rider_offer(
    rider_id: str,
    offer_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AcceptOfferResponse:
    offer = accept_offer(db, rider_id, offer_id, current_user)
    order = db.get(Order, offer.order_id)
    if order is not None:
        publish_order_event(order.id, build_tracking_snapshot(db, order))
    return AcceptOfferResponse(
        offer_id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
    )


@router.post("/{rider_id}/location", response_model=RiderResponse)
def post_rider_location(
    rider_id: str,
    payload: RiderLocationRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RiderResponse:
    rider = update_rider_location(db, rider_id, payload.lat, payload.lng, current_user)
    publish_rider_location_to_active_orders(db, rider.user_id)
    return RiderResponse(
        id=rider.user_id,
        lat=rider.lat,
        lng=rider.lng,
        capacity=rider.capacity,
        active_orders=get_active_order_count(db, rider.user_id),
        is_online=is_rider_online(rider),
        last_seen_at=rider.last_seen_at,
    )


@router.get("/nearby", response_model=list[NearbyRiderResponse])
def get_nearby_riders(
    lat: float = Query(ge=-90, le=90),
    lng: float = Query(ge=-180, le=180),
    radius_m: float = Query(default=5000.0, gt=0, le=50000),
    limit: int = Query(default=10, ge=1, le=100),
    _user: User = Depends(require_role("admin", "restaurant")),
    db: Session = Depends(get_db),
) -> list[NearbyRiderResponse]:
    nearby = find_nearby_riders(db, lat, lng, radius_meters=radius_m, limit=limit)
    return [
        NearbyRiderResponse(
            id=rider.user_id,
            lat=rider.lat,
            lng=rider.lng,
            distance_m=distance_m,
            capacity=rider.capacity,
            active_orders=active_orders,
        )
        for rider, distance_m, active_orders in nearby
    ]
