from unittest.mock import patch

from redis.exceptions import RedisError
from fastapi import Request

from app.config import settings
from app.services.rate_limit import rate_limit_rule
from app.utils.security import create_access_token


class FakeRedis:
    def __init__(self, result: int | Exception) -> None:
        self.result = result
        self.eval_calls: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return None

    async def eval(self, *args):
        self.eval_calls.append(args)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_rate_limit_returns_consistent_429_when_bucket_is_exhausted(
    client,
    monkeypatch,
):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    redis_client = FakeRedis(21)
    with patch("app.main.aioredis.from_url", return_value=redis_client):
        response = client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "password123"},
        )

    assert response.status_code == 429
    assert response.json() == {
        "error": {
            "code": "RATE_LIMIT_EXCEEDED",
            "message": "Too many requests; try again later",
        }
    }
    assert response.headers["Retry-After"] == "60"
    assert response.headers["X-RateLimit-Limit"] == "20"
    assert len(redis_client.eval_calls) == 1
    script, keys_count, key, window = redis_client.eval_calls[0]
    assert "redis.call('INCR'" in script
    assert keys_count == 1
    assert key == "tomato:rate:testclient:POST /api/auth/login"
    assert window == 60


def test_rate_limit_fails_closed_when_redis_is_unavailable(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    redis_client = FakeRedis(RedisError("unavailable"))
    with patch("app.main.aioredis.from_url", return_value=redis_client):
        response = client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "password123"},
        )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "RATE_LIMITER_UNAVAILABLE"


def test_rider_location_limit_is_scoped_to_the_verified_rider_token():
    rider_id = "rider-123"
    token = create_access_token(rider_id, "rider")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/riders/rider-123/location",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
        }
    )

    key, limit, window_seconds = rate_limit_rule(request)

    assert key == (
        "tomato:rate:127.0.0.1:rider-123:POST /api/riders/:id/location"
    )
    assert limit == 120
    assert window_seconds == 60
