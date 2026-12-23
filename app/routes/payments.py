import json

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.services.payments import process_payment_webhook, verify_webhook_signature
from app.utils.errors import AppError

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
) -> dict:
    raw_body = await request.body()
    verify_webhook_signature(raw_body, x_signature)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AppError(400, "INVALID_JSON", "Request body must be valid JSON")

    if not isinstance(payload, dict):
        raise AppError(400, "INVALID_JSON", "JSON payload must be an object")

    return process_payment_webhook(db, payload)
