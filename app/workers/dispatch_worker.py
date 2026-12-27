import logging
from datetime import UTC, datetime

from sqlalchemy import select
from rq import SimpleWorker

from app.database import SessionLocal
from app.models.offer import DispatchOffer
from app.models.order import Order
from app.services.dispatch import OFFER_TIMEOUT_SECONDS, dispatch_order, expire_offer
from app.workers.queue import (
    QUEUE_NAME,
    enqueue_dispatch,
    enqueue_dispatch_retry,
    enqueue_expire_offer,
    get_redis_connection,
)

logger = logging.getLogger(__name__)
DISPATCH_RETRY_SECONDS = 5
MAX_DISPATCH_RETRIES = 12


def dispatch_order_job(order_id: str, retry_attempt: int = 0) -> str | None:
    db = SessionLocal()
    try:
        offer = dispatch_order(db, order_id)
        if offer is None:
            order = db.get(Order, order_id)
            pending_offer = db.scalar(
                select(DispatchOffer.id).where(
                    DispatchOffer.order_id == order_id,
                    DispatchOffer.status == "PENDING",
                    DispatchOffer.expires_at > datetime.now(UTC),
                )
            )
            if (
                order is not None
                and order.status == "READY"
                and order.rider_id is None
                and order.restaurant_lat is not None
                and order.restaurant_lng is not None
                and pending_offer is None
                and retry_attempt < MAX_DISPATCH_RETRIES
            ):
                enqueue_dispatch_retry(
                    order_id,
                    retry_attempt + 1,
                    DISPATCH_RETRY_SECONDS,
                )
            return None
        enqueue_expire_offer(offer.id, delay_seconds=OFFER_TIMEOUT_SECONDS)
        return offer.id
    finally:
        db.close()


def expire_offer_job(offer_id: str) -> bool:
    db = SessionLocal()
    try:
        order_id = expire_offer(db, offer_id)
        if order_id is None:
            return False
        enqueue_dispatch(order_id)
        return True
    finally:
        db.close()


if __name__ == "__main__":
    # SimpleWorker avoids macOS fork() crashes and uses less RAM.
    conn = get_redis_connection()
    worker = SimpleWorker([QUEUE_NAME], connection=conn)
    logger.info("Starting RQ worker on queue '%s'", QUEUE_NAME)
    worker.work(with_scheduler=True)
