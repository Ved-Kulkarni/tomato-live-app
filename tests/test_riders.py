from datetime import UTC, datetime, timedelta

from app.models.order import Order
from app.models.rider import Rider
from app.services.auth import register_user


def _register(client, email: str, role: str) -> dict:
    res = client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "role": role},
    )
    assert res.status_code == 201
    return res.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_rider_location_update_and_auth(client):
    r1 = _register(client, "r1@example.com", "rider")
    r2 = _register(client, "r2@example.com", "rider")

    res = client.post(
        f"/api/riders/{r1['user']['id']}/location",
        json={"lat": 12.9716, "lng": 77.5946},
        headers=_auth(r1["access_token"]),
    )
    assert res.status_code == 200
    body = res.json()
    assert body["id"] == r1["user"]["id"]
    assert body["lat"] == 12.9716
    assert body["is_online"] is True
    assert body["capacity"] == 2
    assert body["active_orders"] == 0

    # Another rider cannot overwrite r1's location
    denied = client.post(
        f"/api/riders/{r1['user']['id']}/location",
        json={"lat": 12.98, "lng": 77.60},
        headers=_auth(r2["access_token"]),
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"


def test_nearby_riders_filters_offline_far_and_full(client, db_session):
    admin_user, admin_token = register_user(
        db_session,
        "admin@example.com",
        "password123",
        "admin",
    )
    admin = {
        "user": {"id": admin_user.id},
        "access_token": admin_token,
    }
    rest = _register(client, "rest@example.com", "restaurant")
    cust = _register(client, "cust@example.com", "customer")

    near_rider = _register(client, "near@example.com", "rider")
    mid_rider = _register(client, "mid@example.com", "rider")
    offline_rider = _register(client, "offline@example.com", "rider")
    full_rider = _register(client, "full@example.com", "rider")
    far_rider = _register(client, "far@example.com", "rider")

    base_lat, base_lng = 12.9716, 77.5946

    # Place riders
    for rider, lat, lng in [
        (near_rider, base_lat + 0.002, base_lng),   # ~222m
        (mid_rider, base_lat + 0.010, base_lng),    # ~1.1km
        (offline_rider, base_lat + 0.001, base_lng),
        (full_rider, base_lat + 0.001, base_lng),
        (far_rider, base_lat + 0.2, base_lng),      # ~22km
    ]:
        res = client.post(
            f"/api/riders/{rider['user']['id']}/location",
            json={"lat": lat, "lng": lng},
            headers=_auth(rider["access_token"]),
        )
        assert res.status_code == 200

    # Make offline_rider silent for 90 seconds (> 60s threshold)
    offline_row = db_session.get(Rider, offline_rider["user"]["id"])
    offline_row.last_seen_at = datetime.now(UTC) - timedelta(seconds=90)

    # Fill full_rider up to capacity=2
    full_row = db_session.get(Rider, full_rider["user"]["id"])
    full_row.capacity = 2
    for i in range(2):
        db_session.add(
            Order(
                customer_id=cust["user"]["id"],
                restaurant_id=rest["user"]["id"],
                rider_id=full_rider["user"]["id"],
                idempotency_key=f"full-{i}",
                status="PICKED_UP",
                payment_status="SUCCEEDED",
                total=100,
            )
        )
    db_session.commit()

    nearby = client.get(
        "/api/riders/nearby",
        params={"lat": base_lat, "lng": base_lng, "radius_m": 5000},
        headers=_auth(admin["access_token"]),
    )
    assert nearby.status_code == 200
    ids = [row["id"] for row in nearby.json()]
    assert ids == [near_rider["user"]["id"], mid_rider["user"]["id"]]
    assert nearby.json()[0]["distance_m"] < nearby.json()[1]["distance_m"]
