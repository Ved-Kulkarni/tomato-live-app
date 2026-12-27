import hashlib
import hmac
import json
import time

from app.config import settings
from app.models.order import Order
from app.models.payment import PaymentEvent

TEST_SECRET = "test-webhook-secret-pytest"


def _sign(raw_body: bytes, secret: str = TEST_SECRET, ts: int | None = None) -> str:
    timestamp = int(time.time()) if ts is None else ts
    msg = f"{timestamp}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def _setup_order(client, total: float = 350.0) -> tuple[dict, dict, str]:
    c = client.post(
        "/api/auth/register",
        json={"email": "paycust@example.com", "password": "password123", "role": "customer"},
    ).json()
    r = client.post(
        "/api/auth/register",
        json={"email": "payrest@example.com", "password": "password123", "role": "restaurant"},
    ).json()
    order = client.post(
        "/api/orders",
        json={"restaurant_id": r["user"]["id"], "total": total},
        headers={"Authorization": f"Bearer {c['access_token']}", "Idempotency-Key": "pay-1"},
    ).json()
    return c, r, order["id"]


def test_valid_payment_webhook_marks_paid_and_replays_idempotently(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "payment_webhook_secret", TEST_SECRET)
    _, restaurant, order_id = _setup_order(client, total=350.0)

    payload = {
        "id": "evt_001",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": 350.0},
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = _sign(raw)

    res = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "processed"
    assert res.json()["order_status"] == "PLACED"

    order = db_session.get(Order, order_id)
    assert order.payment_status == "SUCCEEDED"
    assert order.status == "PLACED"

    accepted = client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {restaurant['access_token']}"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ACCEPTED"

    # Replaying same event ID returns 200 duplicate without adding another PaymentEvent
    replay = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": sig},
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "duplicate"
    assert db_session.query(PaymentEvent).count() == 1


def test_forged_and_missing_signatures_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "payment_webhook_secret", TEST_SECRET)
    _, _, order_id = _setup_order(client)

    raw = json.dumps(
        {"id": "evt_bad", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 350.0}}
    ).encode("utf-8")

    missing = client.post("/api/payments/webhook", content=raw, headers={"Content-Type": "application/json"})
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "MISSING_SIGNATURE"

    forged = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": _sign(raw, secret="wrong-secret")},
    )
    assert forged.status_code == 401
    assert forged.json()["error"]["code"] == "INVALID_SIGNATURE"


def test_stale_timestamp_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "payment_webhook_secret", TEST_SECRET)
    _, _, order_id = _setup_order(client)

    raw = json.dumps(
        {"id": "evt_old", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 350.0}}
    ).encode("utf-8")
    stale_sig = _sign(raw, ts=int(time.time()) - 600)

    res = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": stale_sig},
    )
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "SIGNATURE_EXPIRED"


def test_amount_mismatch_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "payment_webhook_secret", TEST_SECRET)
    _, _, order_id = _setup_order(client, total=350.0)

    raw = json.dumps(
        {"id": "evt_amt", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 1.0}}
    ).encode("utf-8")

    res = client.post(
        "/api/payments/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Signature": _sign(raw)},
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "AMOUNT_MISMATCH"


def test_eval_actors_gated_by_flag_and_exact_contract(client, monkeypatch):
    monkeypatch.setattr(settings, "enable_eval_hooks", False)
    off = client.post(
        "/api/eval/actors",
        json={"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 12.97, "lng": 77.59}},
    )
    assert off.status_code == 404

    monkeypatch.setattr(settings, "enable_eval_hooks", True)
    on = client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 12.97, "lng": 77.59},
            "rider_capacity": 3,
        },
    )
    assert on.status_code == 200
    data = on.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert {"id", "token", "capacity"}.issubset(data["riders"][0].keys())
    assert data["riders"][0]["capacity"] == 3
    assert {"id", "token"}.issubset(data["restaurants"][0].keys())
    assert {"id", "token"}.issubset(data["customers"][0].keys())


def test_demo_payment_is_feature_flagged_and_persists_order_state(client, monkeypatch):
    from app.config import settings

    customer, _, order_id = _setup_order(client, total=299.0)

    monkeypatch.setattr(settings, "enable_eval_hooks", False)
    disabled = client.post(f"/api/eval/orders/{order_id}/demo-payment")
    assert disabled.status_code == 404

    monkeypatch.setattr(settings, "enable_eval_hooks", True)
    paid = client.post(f"/api/eval/orders/{order_id}/demo-payment")
    assert paid.status_code == 200
    assert paid.json()["payment_status"] == "SUCCEEDED"
    assert paid.json()["status"] == "PLACED"

    persisted = client.get(
        f"/api/orders/{order_id}",
        headers={"Authorization": f"Bearer {customer['access_token']}"},
    )
    assert persisted.status_code == 200
    assert persisted.json()["payment_status"] == "SUCCEEDED"
    assert persisted.json()["status"] == "PLACED"
