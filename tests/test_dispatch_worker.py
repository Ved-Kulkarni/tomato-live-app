from types import SimpleNamespace
from unittest.mock import Mock

from app.workers import dispatch_worker


def test_dispatch_job_retries_when_no_rider_is_currently_available(monkeypatch):
    db = Mock()
    db.get.return_value = SimpleNamespace(
        status="READY",
        rider_id=None,
        restaurant_lat=12.97,
        restaurant_lng=77.59,
    )
    db.scalar.return_value = None
    enqueue_retry = Mock()

    monkeypatch.setattr(dispatch_worker, "SessionLocal", lambda: db)
    monkeypatch.setattr(dispatch_worker, "dispatch_order", lambda *_args: None)
    monkeypatch.setattr(dispatch_worker, "enqueue_dispatch_retry", enqueue_retry)

    assert dispatch_worker.dispatch_order_job("order-1") is None
    enqueue_retry.assert_called_once_with("order-1", 1, dispatch_worker.DISPATCH_RETRY_SECONDS)
    db.close.assert_called_once()


def test_dispatch_job_does_not_retry_orders_without_restaurant_coordinates(monkeypatch):
    db = Mock()
    db.get.return_value = SimpleNamespace(
        status="READY",
        rider_id=None,
        restaurant_lat=None,
        restaurant_lng=None,
    )
    db.scalar.return_value = None
    enqueue_retry = Mock()

    monkeypatch.setattr(dispatch_worker, "SessionLocal", lambda: db)
    monkeypatch.setattr(dispatch_worker, "dispatch_order", lambda *_args: None)
    monkeypatch.setattr(dispatch_worker, "enqueue_dispatch_retry", enqueue_retry)

    assert dispatch_worker.dispatch_order_job("order-1") is None
    enqueue_retry.assert_not_called()
    db.close.assert_called_once()


def test_expired_offer_job_requeues_its_order(monkeypatch):
    db = Mock()
    enqueue_dispatch = Mock()
    monkeypatch.setattr(dispatch_worker, "SessionLocal", lambda: db)
    monkeypatch.setattr(dispatch_worker, "expire_offer", lambda *_args: "order-1")
    monkeypatch.setattr(dispatch_worker, "enqueue_dispatch", enqueue_dispatch)

    assert dispatch_worker.expire_offer_job("offer-1") is True
    enqueue_dispatch.assert_called_once_with("order-1")
    db.close.assert_called_once()
