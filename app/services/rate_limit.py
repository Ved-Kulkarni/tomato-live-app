from fastapi import Request

from app.utils.errors import AppError
from app.utils.security import decode_access_token

RATE_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return count
"""

_LIMITS: dict[str, tuple[int, int]] = {
    "POST /api/auth/register": (10, 60),
    "POST /api/auth/login": (20, 60),
    "POST /api/orders": (30, 60),
    "POST /api/support/ask": (20, 60),
    "POST /api/payments/webhook": (600, 60),
    "POST /api/orders/:id/status": (300, 60),
    "POST /api/riders/:id/location": (120, 60),
    "POST /api/riders/:id/offers/:offer_id/accept": (300, 60),
}


def rate_limit_rule(request: Request) -> tuple[str, int, int] | None:
    method = request.method.upper()
    path = request.url.path
    route_key = f"{method} {path}"

    segments = path.strip("/").split("/")
    if (
        method == "POST"
        and len(segments) == 4
        and segments[:2] == ["api", "orders"]
        and segments[3] == "status"
    ):
        route_key = "POST /api/orders/:id/status"
    elif (
        method == "POST"
        and len(segments) == 4
        and segments[:2] == ["api", "riders"]
        and segments[3] == "location"
    ):
        route_key = "POST /api/riders/:id/location"
    elif (
        method == "POST"
        and len(segments) == 6
        and segments[:2] == ["api", "riders"]
        and segments[3] == "offers"
        and segments[5] == "accept"
    ):
        route_key = "POST /api/riders/:id/offers/:offer_id/accept"

    rule = _LIMITS.get(route_key)
    if rule is None:
        return None

    limit, window_seconds = rule
    client_ip = request.client.host if request.client is not None else "unknown"
    identity = client_ip
    scheme, separator, token = request.headers.get("authorization", "").partition(" ")
    if scheme.casefold() == "bearer" and separator and token:
        try:
            identity = f"{client_ip}:{decode_access_token(token)['sub']}"
        except AppError:
            pass

    return f"tomato:rate:{identity}:{route_key}", limit, window_seconds
