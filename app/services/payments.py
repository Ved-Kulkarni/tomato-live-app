import hashlib
import hmac
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.order import Order
from app.models.payment import PaymentEvent
from app.utils.errors import AppError

TIMESTAMP_TOLERANCE_SECONDS = 300


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> None:
    secret = settings.payment_webhook_secret
    if not secret:
        raise AppError(500, "WEBHOOK_SECRET_NOT_CONFIGURED", "Payment webhook secret is not set")

    if not signature_header:
        raise AppError(401, "MISSING_SIGNATURE", "Missing X-Signature header")

    parts: dict[str, str] = {}
    for item in signature_header.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip()] = v.strip()

    ts_raw = parts.get("t")
    sig_hex = parts.get("v1")
    if not ts_raw or not sig_hex:
        raise AppError(401, "INVALID_SIGNATURE", "Malformed X-Signature header")

    try:
        timestamp = int(ts_raw)
    except ValueError:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid timestamp in X-Signature header")

    if abs(int(time.time()) - timestamp) > TIMESTAMP_TOLERANCE_SECONDS:
        raise AppError(401, "SIGNATURE_EXPIRED", "Webhook timestamp is outside allowed window")

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected, sig_hex):
        raise AppError(401, "INVALID_SIGNATURE", "Webhook signature verification failed")


def process_payment_webhook(db: Session, payload: dict) -> dict:
    event_id = str(payload.get("id", "")).strip()
    event_type = str(payload.get("type", "")).strip()
    data = payload.get("data")

    if not event_id or not event_type or not isinstance(data, dict):
        raise AppError(400, "INVALID_WEBHOOK_PAYLOAD", "Payload must include id, type, and data")

    order_id = str(data.get("order_id", "")).strip()
    amount_raw = data.get("amount")
    if not order_id or amount_raw is None:
        raise AppError(400, "INVALID_WEBHOOK_PAYLOAD", "data must include order_id and amount")

    try:
        amount = Decimal(str(amount_raw)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise AppError(400, "INVALID_AMOUNT", "Invalid payment amount")

    # Idempotency check: replayed events return 200 without re-processing.
    existing = db.get(PaymentEvent, event_id)
    if existing is not None:
        return {"status": "duplicate", "event_id": event_id, "order_id": existing.order_id}

    order = db.get(Order, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if amount != order.total:
        raise AppError(400, "AMOUNT_MISMATCH", "Payment amount does not match order total")

    now = datetime.now(UTC)
    if event_type == "payment.succeeded":
        order.payment_status = "SUCCEEDED"
        if order.status == "PLACED":
            order.status = "ACCEPTED"
            order.accepted_at = now
        order.updated_at = now
    elif event_type == "payment.failed":
        if order.payment_status != "SUCCEEDED":
            order.payment_status = "FAILED"
            order.updated_at = now
    else:
        raise AppError(400, "UNSUPPORTED_EVENT_TYPE", f"Unsupported event type: {event_type}")

    db.add(
        PaymentEvent(
            event_id=event_id,
            order_id=order.id,
            event_type=event_type,
            amount=amount,
            processed_at=now,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "duplicate", "event_id": event_id, "order_id": order.id}

    return {
        "status": "processed",
        "event_id": event_id,
        "order_id": order.id,
        "order_status": order.status,
        "payment_status": order.payment_status,
    }
