from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx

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


def _create_order(client, customer: dict, rest: dict, key: str) -> str:
    res = client.post(
        "/api/orders",
        json={"restaurant_id": rest["user"]["id"], "total": 250},
        headers={**_auth(customer["access_token"]), "Idempotency-Key": key},
    )
    assert res.status_code == 201
    return res.json()["id"]


def test_support_ask_uses_tools_and_classifies_delay(client, db_session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "")
    cust = _register(client, "sc@example.com", "customer")
    rest = _register(client, "sr@example.com", "restaurant")
    order_id = _create_order(client, cust, rest, "sup-1")

    # Simulate an order stuck READY with no rider for 12 minutes
    order = db_session.get(Order, order_id)
    order.payment_status = "SUCCEEDED"
    order.status = "READY"
    order.ready_at = datetime.now(UTC) - timedelta(minutes=12)
    db_session.commit()

    with patch("app.services.ai_support._call_ollama") as call_llm:
        res = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Why is my order late?"},
            headers=_auth(cust["access_token"]),
        )
    assert res.status_code == 200
    body = res.json()
    assert body["order_id"] == order_id
    assert body["delay_reason"] == "NO_RIDER_AVAILABLE"
    assert "get_order_delay_information" in body["tools_used"]
    assert "get_rider_location" in body["tools_used"]
    assert "no rider is currently available" in body["answer"]
    assert "Current order status: READY." in body["answer"]
    assert body["model"] == "database-tools"
    call_llm.assert_not_called()


def test_where_answer_uses_database_status_not_model_claim(client, db_session, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "")
    customer = _register(client, "grounded-customer@example.com", "customer")
    restaurant = _register(client, "grounded-restaurant@example.com", "restaurant")
    order_id = _create_order(client, customer, restaurant, "grounded-where")
    order = db_session.get(Order, order_id)
    order.status = "READY"
    order.payment_status = "SUCCEEDED"
    db_session.commit()

    with patch(
        "app.services.ai_support._call_ollama",
        return_value={"message": {"content": "Your order is DELIVERED."}},
    ) as call_llm:
        response = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Where is my order?"},
            headers=_auth(customer["access_token"]),
        )

    assert response.status_code == 200
    body = response.json()
    assert "Your order is READY." in body["answer"]
    assert "DELIVERED" not in body["answer"]
    assert "get_order_details" in body["tools_used"]
    assert "get_rider_location" in body["tools_used"]
    call_llm.assert_not_called()


def test_where_answer_reports_missing_rider_location(client, db_session):
    customer = _register(client, "location-customer@example.com", "customer")
    restaurant = _register(client, "location-restaurant@example.com", "restaurant")
    rider = _register(client, "location-rider@example.com", "rider")
    order_id = _create_order(client, customer, restaurant, "missing-rider-location")
    order = db_session.get(Order, order_id)
    order.status = "PICKED_UP"
    order.rider_id = rider["user"]["id"]
    db_session.commit()

    response = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Where is my order?"},
        headers=_auth(customer["access_token"]),
    )

    assert response.status_code == 200
    assert "Rider location has not been reported yet" in response.json()["answer"]


def test_support_ask_rejects_unknown_and_unauthorized_orders(client):
    cust = _register(client, "sc2@example.com", "customer")
    stranger = _register(client, "ss2@example.com", "customer")
    rest = _register(client, "sr2@example.com", "restaurant")
    order_id = _create_order(client, cust, rest, "sup-2")

    unknown = client.post(
        "/api/support/ask",
        json={"order_id": "does-not-exist", "question": "Where is it?"},
        headers=_auth(cust["access_token"]),
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "ORDER_NOT_FOUND"

    denied = client.post(
        "/api/support/ask",
        json={"order_id": order_id, "question": "Where is it?"},
        headers=_auth(stranger["access_token"]),
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "FORBIDDEN"


def test_support_ask_returns_503_when_ollama_unavailable(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "")
    cust = _register(client, "sc3@example.com", "customer")
    rest = _register(client, "sr3@example.com", "restaurant")
    order_id = _create_order(client, cust, rest, "sup-3")

    with patch("app.services.ai_support.httpx.post", side_effect=httpx.ConnectError("refused")):
        res = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Can I change my order?"},
            headers=_auth(cust["access_token"]),
        )
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "LLM_UNAVAILABLE"


def test_support_ask_uses_groq_when_api_key_set(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "groq_api_key", "test-groq-key-not-real")
    cust = _register(client, "sg@example.com", "customer")
    rest = _register(client, "sgr@example.com", "restaurant")
    order_id = _create_order(client, cust, rest, "sup-groq")

    fake_groq = [
        {
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "get_order_details",
                            "arguments": f'{{"order_id": "{order_id}"}}',
                        },
                    }
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "content": "Your order is currently PLACED and waiting for payment.",
            }
        },
    ]

    with patch("app.services.ai_support._call_groq", side_effect=fake_groq):
        res = client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": "Can I change my order?"},
            headers=_auth(cust["access_token"]),
        )
    assert res.status_code == 200
    body = res.json()
    assert body["order_id"] == order_id
    assert "get_order_details" in body["tools_used"]
    assert body["model"] == settings.groq_model
