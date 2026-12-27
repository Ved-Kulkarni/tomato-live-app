from datetime import timedelta

from redis import Redis
from rq import Queue

from app.config import settings

QUEUE_NAME = "dispatch"


def get_redis_connection() -> Redis:
    return Redis.from_url(settings.redis_url)


def get_dispatch_queue() -> Queue:
    return Queue(name=QUEUE_NAME, connection=get_redis_connection())


def enqueue_dispatch(order_id: str) -> None:
    from app.workers.dispatch_worker import dispatch_order_job

    queue = get_dispatch_queue()
    queue.enqueue(dispatch_order_job, order_id)


def enqueue_dispatch_retry(order_id: str, retry_attempt: int, delay_seconds: int) -> None:
    from app.workers.dispatch_worker import dispatch_order_job

    queue = get_dispatch_queue()
    queue.enqueue_in(
        timedelta(seconds=delay_seconds),
        dispatch_order_job,
        order_id,
        retry_attempt,
    )


def enqueue_expire_offer(offer_id: str, delay_seconds: int) -> None:
    from app.workers.dispatch_worker import expire_offer_job

    queue = get_dispatch_queue()
    queue.enqueue_in(timedelta(seconds=delay_seconds), expire_offer_job, offer_id)
