from pathlib import Path
import logging

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
import redis.asyncio as aioredis
from redis.exceptions import RedisError
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.config import settings
from app.routes import auth, eval as eval_routes, orders, payments, riders, support
from app.services.rate_limit import RATE_LIMIT_SCRIPT, rate_limit_rule
from app.utils.errors import error_response, register_exception_handlers

STATIC_DIR = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Tomato Live API",
    description="Order dispatch, live rider tracking, payment webhooks, and AI support.",
    version="0.1.0",
    docs_url="/docs",
)

register_exception_handlers(app)


@app.middleware("http")
async def apply_rate_limits(
    request: Request,
    call_next: RequestResponseEndpoint,
) -> Response:
    if not settings.rate_limit_enabled:
        return await call_next(request)

    rule = rate_limit_rule(request)
    if rule is None:
        return await call_next(request)

    key, limit, window_seconds = rule
    try:
        async with aioredis.from_url(
            settings.redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
        ) as redis_client:
            count = int(
                await redis_client.eval(
                    RATE_LIMIT_SCRIPT,
                    1,
                    key,
                    window_seconds,
                )
            )
    except RedisError:
        logger.exception("Rate-limit store unavailable")
        return error_response(
            503,
            "RATE_LIMITER_UNAVAILABLE",
            "Request rate limiter is temporarily unavailable",
        )

    if count > limit:
        response = error_response(
            429,
            "RATE_LIMIT_EXCEEDED",
            "Too many requests; try again later",
        )
        response.headers["Retry-After"] = str(window_seconds)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = "0"
        return response

    response = await call_next(request)
    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(max(0, limit - count))
    return response


app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(eval_routes.router)
app.include_router(support.router)


@app.get("/", include_in_schema=False)
def frontend() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}
