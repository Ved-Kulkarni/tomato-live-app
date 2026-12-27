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

    # Fake two-round Ollama response: round 1 asks for tool, round 2 answers from tool data
    fake_responses = [
        {
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {
                        "function": {
                            "name": "get_order_delay_information",
                            "arguments": {"order_id": order_id},
                        }
                    },
                    {
                        "function": {
                            "name": "get_rider_location",
                            "arguments": {"order_id": order_id},
                        }
                    },
                ],
            }
        },
        {
            "message": {
                "role": "assistant",
                "content": "Your order is READY and waiting for a rider to be assigned.",
            }
        },
    ]

    with patch("app.services.ai_support._call_ollama", side_effect=fake_responses):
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
    assert "READY" in body["answer"]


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
            json={"order_id": order_id, "question": "Where is my order?"},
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
            json={"order_id": order_id, "question": "Where is my order?"},
            headers=_auth(cust["access_token"]),
        )
    assert res.status_code == 200
    body = res.json()
    assert body["order_id"] == order_id
    assert "get_order_details" in body["tools_used"]
    assert body["model"] == settings.groq_model
