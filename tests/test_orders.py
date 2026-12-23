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


def _create_order(client, customer_token: str, restaurant_id: str, idem_key: str, **extra):
    headers = {**_auth(customer_token), "Idempotency-Key": idem_key}
    body = {"restaurant_id": restaurant_id, "total": 250.5, **extra}
    return client.post("/api/orders", json=body, headers=headers)


def test_create_order_and_idempotency(client, db_session):
    customer = _register(client, "cust1@example.com", "customer")
    restaurant = _register(client, "rest1@example.com", "restaurant")

    first = _create_order(client, customer["access_token"], restaurant["user"]["id"], "key-1")
    assert first.status_code == 201
    data = first.json()
    assert data["status"] == "PLACED"
    assert data["payment_status"] == "PENDING"
    assert data["total"] == 250.5
    assert "id" in data

    # Replaying same key returns the exact same order with 200 OK
    second = _create_order(client, customer["access_token"], restaurant["user"]["id"], "key-1")
    assert second.status_code == 200
    assert second.json()["id"] == data["id"]

    # Only one row exists in DB
    assert db_session.query(Order).count() == 1


def test_different_customers_can_reuse_idempotency_key(client):
    c1 = _register(client, "c1@example.com", "customer")
    c2 = _register(client, "c2@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")

    o1 = _create_order(client, c1["access_token"], rest["user"]["id"], "same-key")
    o2 = _create_order(client, c2["access_token"], rest["user"]["id"], "same-key")
    assert o1.status_code == 201
    assert o2.status_code == 201
    assert o1.json()["id"] != o2.json()["id"]


def test_missing_idempotency_key_returns_400(client):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")

    res = client.post(
        "/api/orders",
        json={"restaurant_id": rest["user"]["id"], "total": 100},
        headers=_auth(customer["access_token"]),
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "MISSING_IDEMPOTENCY_KEY"


def test_order_total_computed_from_items(client):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")

    headers = {**_auth(customer["access_token"]), "Idempotency-Key": "items-key"}
    res = client.post(
        "/api/orders",
        json={
            "restaurant_id": rest["user"]["id"],
            "items": [
                {"name": "Margherita Pizza", "qty": 2, "price": 199.5},
                {"name": "Soda", "qty": 1, "price": 40},
            ],
        },
        headers=headers,
    )
    assert res.status_code == 201
    assert res.json()["total"] == 439.0


def test_get_order_authorization(client):
    owner = _register(client, "owner@example.com", "customer")
    stranger = _register(client, "stranger@example.com", "customer")
    rest = _register(client, "rest@example.com", "restaurant")

    order = _create_order(client, owner["access_token"], rest["user"]["id"], "k1").json()

    assert client.get(f"/api/orders/{order['id']}", headers=_auth(owner["access_token"])).status_code == 200
    assert client.get(f"/api/orders/{order['id']}", headers=_auth(rest["access_token"])).status_code == 200

    denied = client.get(f"/api/orders/{order['id']}", headers=_auth(stranger["access_token"]))
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"


def test_accept_requires_payment_and_full_lifecycle(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")
    rider = _register(client, "rider@example.com", "rider")

    order_id = _create_order(client, customer["access_token"], rest["user"]["id"], "life-1").json()["id"]

    # Illegal skip: PLACED -> READY
    skip = client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "READY"},
        headers=_auth(rest["access_token"]),
    )
    assert skip.status_code == 409
    assert skip.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"

    # Cannot accept before payment succeeds
    unpaid = client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers=_auth(rest["access_token"]),
    )
    assert unpaid.status_code == 409
    assert unpaid.json()["error"]["code"] == "PAYMENT_REQUIRED"

    # Simulate paid order and assigned rider (Phases 4 & 5 automate these)
    order_row = db_session.get(Order, order_id)
    order_row.payment_status = "SUCCEEDED"
    order_row.rider_id = rider["user"]["id"]
    db_session.commit()

    # Legal transitions
    for status_val, token in [
        ("ACCEPTED", rest["access_token"]),
        ("READY", rest["access_token"]),
        ("PICKED_UP", rider["access_token"]),
        ("DELIVERED", rider["access_token"]),
    ]:
        res = client.post(
            f"/api/orders/{order_id}/status",
            json={"status": status_val},
            headers=_auth(token),
        )
        assert res.status_code == 200
        assert res.json()["status"] == status_val

    # Cannot transition out of DELIVERED
    after = client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "CANCELLED"},
        headers=_auth(customer["access_token"]),
    )
    assert after.status_code == 409


def test_cancellation_rules(client, db_session):
    customer = _register(client, "c@example.com", "customer")
    rest = _register(client, "r@example.com", "restaurant")

    # Customer can cancel PLACED
    o1 = _create_order(client, customer["access_token"], rest["user"]["id"], "cancel-1").json()["id"]
    c1 = client.post(
        f"/api/orders/{o1}/status",
        json={"status": "CANCELLED"},
        headers=_auth(customer["access_token"]),
    )
    assert c1.status_code == 200
    assert c1.json()["status"] == "CANCELLED"

    # Customer cannot cancel READY; restaurant can
    o2 = _create_order(client, customer["access_token"], rest["user"]["id"], "cancel-2").json()["id"]
    order_row = db_session.get(Order, o2)
    order_row.payment_status = "SUCCEEDED"
    order_row.status = "READY"
    db_session.commit()

    denied = client.post(
        f"/api/orders/{o2}/status",
        json={"status": "CANCELLED"},
        headers=_auth(customer["access_token"]),
    )
    assert denied.status_code == 409
    assert denied.json()["error"]["code"] == "CANNOT_CANCEL"

    ok = client.post(
        f"/api/orders/{o2}/status",
        json={"status": "CANCELLED"},
        headers=_auth(rest["access_token"]),
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "CANCELLED"
