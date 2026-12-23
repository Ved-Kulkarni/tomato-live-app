from fastapi import FastAPI

from app.routes import auth, orders, riders
from app.utils.errors import register_exception_handlers

app = FastAPI(
    title="Tomato Live API",
    description="Order dispatch, live rider tracking, payment webhooks, and AI support.",
    version="0.1.0",
    docs_url="/docs",
)

register_exception_handlers(app)
app.include_router(auth.router)
app.include_router(orders.router)
app.include_router(riders.router)


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}
