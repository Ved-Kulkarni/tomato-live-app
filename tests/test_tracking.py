import json
from unittest.mock import patch

from app.models.order import Order


def _register(client, email: str, role: str) -> dict:
    res = client.post(
        "/api/auth/register",
        json={"email": email, "password": "password123", "role": role},
    )
    assert res.status_code == 201
    return res.json()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_tracking_sse_authorized_and_returns_eta(client, db_session):
    cust = _register(client, "tc@example.com", "customer")
    stranger = _register(client, "ts@example.com", "customer")
    rest = _register(client, "tr@example.com", "restaurant")
    rider = _register(client, "trider@example.com", "rider")

    order_id = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest["user"]["id"],
            "total": 200,
            "restaurant_lat": 12.9716,
            "restaurant_lng": 77.5946,
            "dropoff_lat": 12.9816,
            "dropoff_lng": 77.5946,
        },
        headers={**_auth(cust["access_token"]), "Idempotency-Key": "track-1"},
    ).json()["id"]

    # Stranger cannot subscribe
    denied = client.get(f"/api/orders/{order_id}/track?max_events=1", headers=_auth(stranger["access_token"]))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"

    # Assign rider and ping location (~1.1 km away from dropoff)
    order = db_session.get(Order, order_id)
    order.payment_status = "SUCCEEDED"
    order.status = "PICKED_UP"
    order.rider_id = rider["user"]["id"]
    db_session.commit()

    with patch("app.routes.riders.publish_rider_location_to_active_orders") as mock_pub:
        loc_res = client.post(
            f"/api/riders/{rider['user']['id']}/location",
            json={"lat": 12.9716, "lng": 77.5946},
            headers=_auth(rider["access_token"]),
        )
        assert loc_res.status_code == 200
        mock_pub.assert_called_once()

    res = client.get(f"/api/orders/{order_id}/track?max_events=1", headers=_auth(cust["access_token"]))
    assert res.status_code == 200
    assert "text/event-stream" in res.headers["content-type"]

    data_line = next(line for line in res.text.splitlines() if line.startswith("data: "))
    event = json.loads(data_line.removeprefix("data: "))
    assert event["order_id"] == order_id
    assert event["status"] == "PICKED_UP"
    assert event["rider_location"] == {"lat": 12.9716, "lng": 77.5946}
    assert isinstance(event["eta_seconds"], int)
    assert 120 <= event["eta_seconds"] <= 200


def test_tracking_terminal_order_ends_with_zero_eta(client, db_session):
    cust = _register(client, "tc2@example.com", "customer")
    rest = _register(client, "tr2@example.com", "restaurant")

    order_id = client.post(
        "/api/orders",
        json={"restaurant_id": rest["user"]["id"], "total": 100},
        headers={**_auth(cust["access_token"]), "Idempotency-Key": "track-2"},
    ).json()["id"]

    order = db_session.get(Order, order_id)
    order.status = "DELIVERED"
    db_session.commit()

    res = client.get(f"/api/orders/{order_id}/track", headers=_auth(cust["access_token"]))
    assert res.status_code == 200
    data_line = next(line for line in res.text.splitlines() if line.startswith("data: "))
    event = json.loads(data_line.removeprefix("data: "))
    assert event["status"] == "DELIVERED"
    assert event["eta_seconds"] == 0
