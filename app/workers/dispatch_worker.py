import logging

from rq import SimpleWorker

from app.database import SessionLocal
from app.services.dispatch import OFFER_TIMEOUT_SECONDS, dispatch_order, expire_offer
from app.workers.queue import QUEUE_NAME, enqueue_dispatch, enqueue_expire_offer, get_redis_connection

logger = logging.getLogger(__name__)


def dispatch_order_job(order_id: str) -> str | None:
    db = SessionLocal()
    try:
        offer = dispatch_order(db, order_id)
        if offer is None:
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
