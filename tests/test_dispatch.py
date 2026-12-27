from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select

from app.models.offer import DispatchOffer
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.services.dispatch import accept_offer, dispatch_order, expire_offer
from app.utils.errors import AppError
from conftest import TestingSessionLocal, test_engine


def _register(client, email: str, role: str) -> dict:
    res = client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "role": role},
    )
    assert res.status_code == 201
    return res.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _place_paid_ready_order(client, db_session, customer, rest, key: str, lat=12.9716, lng=77.5946) -> str:
    res = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest["user"]["id"],
            "total": 200,
            "restaurant_lat": lat,
            "restaurant_lng": lng,
        },
        headers={**_auth(customer["access_token"]), "Idempotency-Key": key},
    )
    assert res.status_code == 201
    order_id = res.json()["id"]

    order = db_session.get(Order, order_id)
    order.payment_status = "SUCCEEDED"
    order.status = "READY"
    db_session.commit()
    return order_id


def _ping_rider(client, rider: dict, lat: float, lng: float) -> None:
    res = client.post(
        f"/api/riders/{rider['user']['id']}/location",
        json={"lat": lat, "lng": lng},
        headers=_auth(rider["access_token"]),
    )
    assert res.status_code == 200


def test_ready_status_enqueues_dispatch_not_inline(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")

    order_id = client.post(
        "/api/orders",
        json={"restaurant_id": rest["user"]["id"], "total": 150, "restaurant_lat": 12.97, "restaurant_lng": 77.59},
        headers={**_auth(customer["access_token"]), "Idempotency-Key": "enq-1"},
    ).json()["id"]

    order = db_session.get(Order, order_id)
    order.payment_status = "SUCCEEDED"
    order.status = "ACCEPTED"
    db_session.commit()

    with patch("app.routes.orders.enqueue_dispatch") as mock_enqueue:
        res = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "READY"},
            headers=_auth(rest["access_token"]),
        )
        assert res.status_code == 200
        retry = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "READY"},
            headers=_auth(rest["access_token"]),
        )
        assert retry.status_code == 200
        assert retry.json()["status"] == "READY"
        assert mock_enqueue.call_count == 2
        mock_enqueue.assert_called_with(order_id)


def test_dispatch_queue_failure_is_reported_and_ready_can_be_retried(client, db_session):
    customer = _register(client, "queue-customer@example.com", "customer")
    rest = _register(client, "queue-restaurant@example.com", "restaurant")
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "queue-failure")
    order = db_session.get(Order, order_id)
    order.status = "ACCEPTED"
    db_session.commit()

    with patch(
        "app.routes.orders.enqueue_dispatch",
        side_effect=RedisError("queue unavailable"),
    ):
        failed = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "READY"},
            headers=_auth(rest["access_token"]),
        )
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "DISPATCH_QUEUE_UNAVAILABLE"
    assert db_session.get(Order, order_id).status == "READY"

    with patch("app.routes.orders.enqueue_dispatch") as enqueue:
        retry = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "READY"},
            headers=_auth(rest["access_token"]),
        )
    assert retry.status_code == 200
    enqueue.assert_called_once_with(order_id)


def test_dispatch_offers_nearest_and_duplicate_jobs_are_idempotent(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    near = _register(client, "near@example.com", "rider")
    far = _register(client, "far@example.com", "rider")

    _ping_rider(client, near, 12.9720, 77.5946)
    _ping_rider(client, far, 12.9800, 77.5946)
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "d1")

    offer1 = dispatch_order(db_session, order_id)
    assert offer1 is not None
    assert offer1.rider_id == near["user"]["id"]

    # Second dispatch call for the same order returns the same active offer
    offer2 = dispatch_order(db_session, order_id)
    assert offer2 is not None
    assert offer2.id == offer1.id
    assert db_session.query(DispatchOffer).count() == 1

    # Exact eval contract for GET /api/riders/:id/offers
    res = client.get(f"/api/riders/{near['user']['id']}/offers", headers=_auth(near["access_token"]))
    assert res.status_code == 200
    assert res.json() == {"offers": [{"offer_id": offer1.id, "order_id": order_id}]}

    # Another rider cannot peek at near's offers
    denied = client.get(f"/api/riders/{near['user']['id']}/offers", headers=_auth(far["access_token"]))
    assert denied.status_code == 403


def test_dispatch_reserves_each_riders_capacity_for_pending_offers(client, db_session):
    customer = _register(client, "capacity-customer@example.com", "customer")
    rest = _register(client, "capacity-restaurant@example.com", "restaurant")
    nearest = _register(client, "capacity-nearest@example.com", "rider")
    next_nearest = _register(client, "capacity-next@example.com", "rider")

    _ping_rider(client, nearest, 12.9716, 77.5946)
    _ping_rider(client, next_nearest, 12.9726, 77.5946)
    order_ids = [
        _place_paid_ready_order(client, db_session, customer, rest, f"capacity-reserve-{i}")
        for i in range(3)
    ]

    offers = [dispatch_order(db_session, order_id) for order_id in order_ids]

    assert [offer.rider_id for offer in offers] == [
        nearest["user"]["id"],
        nearest["user"]["id"],
        next_nearest["user"]["id"],
    ]


def test_surge_prefers_two_order_batch_on_a_compatible_route(client, db_session):
    customer = _register(client, "batch-customer@example.com", "customer")
    rest = _register(client, "batch-restaurant@example.com", "restaurant")
    batch_rider = _register(client, "batch-rider@example.com", "rider")
    closer_rider = _register(client, "closer-rider@example.com", "rider")
    db_session.get(Rider, closer_rider["user"]["id"]).capacity = 1
    db_session.commit()

    _ping_rider(client, batch_rider, 12.9717, 77.5946)
    _ping_rider(client, closer_rider, 12.9730, 77.5946)
    order_ids = [
        _place_paid_ready_order(
            client,
            db_session,
            customer,
            rest,
            f"batch-route-{index}",
        )
        for index in range(4)
    ]
    for order_id in order_ids:
        order = db_session.get(Order, order_id)
        order.dropoff_lat = 12.9816
        order.dropoff_lng = 77.5946
    db_session.commit()

    first_offer = dispatch_order(db_session, order_ids[0])
    assert first_offer.rider_id == batch_rider["user"]["id"]

    # Make a free rider closer; surge-aware dispatch should keep the compatible pair together.
    _ping_rider(client, batch_rider, 12.9736, 77.5946)
    _ping_rider(client, closer_rider, 12.97161, 77.5946)
    second_offer = dispatch_order(db_session, order_ids[1])
    assert second_offer.rider_id == batch_rider["user"]["id"]


def test_accept_offer_assigns_rider(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    rider = _register(client, "rider@example.com", "rider")

    _ping_rider(client, rider, 12.9720, 77.5946)
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "acc-1")
    offer = dispatch_order(db_session, order_id)

    res = client.post(
        f"/api/riders/{rider['user']['id']}/offers/{offer.id}/accept",
        headers=_auth(rider["access_token"]),
    )
    assert res.status_code == 200
    assert res.json()["status"] == "ACCEPTED"

    order = db_session.get(Order, order_id)
    assert order.rider_id == rider["user"]["id"]


def test_late_accept_rejected_and_expired_reassigned_to_next_rider(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    r1 = _register(client, "r1@example.com", "rider")
    r2 = _register(client, "r2@example.com", "rider")

    _ping_rider(client, r1, 12.9720, 77.5946)
    _ping_rider(client, r2, 12.9750, 77.5946)
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "exp-1")

    offer1 = dispatch_order(db_session, order_id)
    assert offer1.rider_id == r1["user"]["id"]

    # Force expiry past 30s deadline
    offer1.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()

    # Late accept must be rejected
    late = client.post(
        f"/api/riders/{r1['user']['id']}/offers/{offer1.id}/accept",
        headers=_auth(r1["access_token"]),
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED"
    assert offer1.status == "PENDING"
    assert expire_offer(db_session, offer1.id) == order_id
    db_session.refresh(offer1)
    assert offer1.status == "EXPIRED"

    # Re-dispatch skips r1 and offers to r2
    offer2 = dispatch_order(db_session, order_id)
    assert offer2 is not None
    assert offer2.rider_id == r2["user"]["id"]


def test_expire_offer_returns_order_id_for_redispatch(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    r1 = _register(client, "r1@example.com", "rider")

    _ping_rider(client, r1, 12.9720, 77.5946)
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "exp-job-1")
    offer = dispatch_order(db_session, order_id)

    # Not yet expired -> returns None
    assert expire_offer(db_session, offer.id) is None

    offer.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db_session.commit()
    assert expire_offer(db_session, offer.id) == order_id
    # Calling twice is safe
    assert expire_offer(db_session, offer.id) is None


def test_cannot_double_assign_same_order_to_two_riders(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    r1 = _register(client, "r1@example.com", "rider")
    r2 = _register(client, "r2@example.com", "rider")

    order_id = _place_paid_ready_order(client, db_session, customer, rest, "race-1")
    future = datetime.now(UTC) + timedelta(seconds=30)

    o1 = DispatchOffer(order_id=order_id, rider_id=r1["user"]["id"], status="PENDING", expires_at=future)
    o2 = DispatchOffer(order_id=order_id, rider_id=r2["user"]["id"], status="PENDING", expires_at=future)
    db_session.add_all([o1, o2])
    db_session.commit()

    first = client.post(
        f"/api/riders/{r1['user']['id']}/offers/{o1.id}/accept",
        headers=_auth(r1["access_token"]),
    )
    assert first.status_code == 200

    second = client.post(
        f"/api/riders/{r2['user']['id']}/offers/{o2.id}/accept",
        headers=_auth(r2["access_token"]),
    )
    assert second.status_code == 409

    order = db_session.get(Order, order_id)
    assert order.rider_id == r1["user"]["id"]


@pytest.mark.skipif(
    test_engine.dialect.name != "postgresql",
    reason="Row-lock concurrency requires PostgreSQL",
)
def test_concurrent_offer_acceptance_assigns_order_once(client, db_session):
    customer = _register(client, "race-customer@example.com", "customer")
    rest = _register(client, "race-restaurant@example.com", "restaurant")
    riders = [
        _register(client, "race-rider1@example.com", "rider"),
        _register(client, "race-rider2@example.com", "rider"),
    ]
    order_id = _place_paid_ready_order(client, db_session, customer, rest, "race-concurrent")
    expires_at = datetime.now(UTC) + timedelta(seconds=30)
    offers = [
        DispatchOffer(
            order_id=order_id,
            rider_id=rider["user"]["id"],
            status="PENDING",
            expires_at=expires_at,
        )
        for rider in riders
    ]
    db_session.add_all(offers)
    db_session.commit()
    barrier = Barrier(2)

    def accept(rider_id: str, offer_id: str) -> str:
        with TestingSessionLocal() as session:
            rider = session.get(User, rider_id)
            barrier.wait(timeout=10)
            try:
                accept_offer(session, rider_id, offer_id, rider)
                return "accepted"
            except AppError:
                return "rejected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                accept,
                (riders[0]["user"]["id"], riders[1]["user"]["id"]),
                (offers[0].id, offers[1].id),
            )
        )

    db_session.expire_all()
    order = db_session.get(Order, order_id)
    accepted_offers = db_session.scalars(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.status == "ACCEPTED",
        )
    ).all()
    assert results.count("accepted") == 1
    assert results.count("rejected") == 1
    assert order.rider_id in {rider["user"]["id"] for rider in riders}
    assert len(accepted_offers) == 1


def test_rider_capacity_enforced_on_accept(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    rider = _register(client, "cap@example.com", "rider")

    rider_row = db_session.get(Rider, rider["user"]["id"])
    rider_row.capacity = 1
    db_session.commit()

    order1 = _place_paid_ready_order(client, db_session, customer, rest, "cap-1")
    order2 = _place_paid_ready_order(client, db_session, customer, rest, "cap-2")
    future = datetime.now(UTC) + timedelta(seconds=30)

    off1 = DispatchOffer(order_id=order1, rider_id=rider["user"]["id"], status="PENDING", expires_at=future)
    off2 = DispatchOffer(order_id=order2, rider_id=rider["user"]["id"], status="PENDING", expires_at=future)
    db_session.add_all([off1, off2])
    db_session.commit()

    res1 = client.post(
        f"/api/riders/{rider['user']['id']}/offers/{off1.id}/accept",
        headers=_auth(rider["access_token"]),
    )
    assert res1.status_code == 200

    res2 = client.post(
        f"/api/riders/{rider['user']['id']}/offers/{off2.id}/accept",
        headers=_auth(rider["access_token"]),
    )
    assert res2.status_code == 409
    assert res2.json()["error"]["code"] == "RIDER_AT_CAPACITY"
