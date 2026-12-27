"""Load simulator: 100 moving riders and 300 completed orders within two minutes.

Requires the API with ENABLE_EVAL_HOOKS=true, Redis, and the dispatch worker.
Use PAYMENT_WEBHOOK_SECRET from the environment or .env for signed test payments.

Usage:
    python -m scripts.simulate --base-url http://localhost:8000
"""

import argparse
import hashlib
import hmac
import json
import math
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import httpx

from app.config import settings

LOCATION_INTERVAL_SECONDS = 5
MAX_SIMULATION_SECONDS = 120
BASE_LAT = 12.9716
BASE_LNG = 77.5946


def sign_webhook(raw_body: bytes, secret: str) -> str:
    timestamp = int(time.time())
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={timestamp},v1={digest}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=50)
    parser.add_argument("--duration-seconds", type=int, default=MAX_SIMULATION_SECONDS)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()

    if min(args.riders, args.orders, args.restaurants, args.customers, args.concurrency) < 1:
        parser.error("riders, orders, restaurants, customers, and concurrency must be positive")
    if args.duration_seconds < 1:
        parser.error("duration-seconds must be positive")

    secret = os.getenv("PAYMENT_WEBHOOK_SECRET") or settings.payment_webhook_secret
    if not secret:
        raise SystemExit("PAYMENT_WEBHOOK_SECRET is required in the environment or .env")

    base = args.base_url.rstrip("/")
    run_id = uuid.uuid4().hex[:12]
    started = time.monotonic()
    deadline = started + args.duration_seconds
    location_stop = Event()
    location_errors: list[str] = []
    location_cycles = 0

    with httpx.Client(base_url=base, timeout=60.0) as client:
        actor_response = client.post(
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": {"lat": BASE_LAT, "lng": BASE_LNG},
                "rider_capacity": 2,
            },
        )
        actor_response.raise_for_status()
        actors = actor_response.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        print(
            f"Created {len(riders)} riders, {len(restaurants)} restaurants, "
            f"{len(customers)} customers"
        )

        def ping_rider(index_and_rider: tuple[int, dict]) -> None:
            index, rider = index_and_rider
            phase = time.monotonic() / 20 + index
            response = client.post(
                f"/api/riders/{rider['id']}/location",
                json={
                    "lat": BASE_LAT + math.sin(phase) * 0.002,
                    "lng": BASE_LNG + math.cos(phase) * 0.002,
                },
                headers={"Authorization": f"Bearer {rider['token']}"},
            )
            response.raise_for_status()

        def move_riders() -> None:
            nonlocal location_cycles
            rider_pool_size = min(4, len(riders))
            with ThreadPoolExecutor(max_workers=rider_pool_size) as pool:
                while not location_stop.is_set():
                    cycle_started = time.monotonic()
                    try:
                        list(pool.map(ping_rider, enumerate(riders)))
                        location_cycles += 1
                    except (httpx.HTTPError, RuntimeError) as error:
                        location_errors.append(str(error))
                    remaining = LOCATION_INTERVAL_SECONDS - (time.monotonic() - cycle_started)
                    location_stop.wait(max(0, remaining))

        location_thread = Thread(target=move_riders, name="rider-location-simulator")
        location_thread.start()

        order_access: dict[str, str] = {}
        accepted_order_ids: list[str] = []
        order_submission_done = Event()
        stop_acceptance = Event()

        def place_pay_and_ready(index: int) -> tuple[str, str]:
            customer = customers[index % len(customers)]
            restaurant = restaurants[index % len(restaurants)]
            total = 200.0
            response = client.post(
                "/api/orders",
                json={
                    "restaurant_id": restaurant["id"],
                    "total": total,
                    "restaurant_lat": BASE_LAT + (index % 10) * 0.0001,
                    "restaurant_lng": BASE_LNG,
                    "dropoff_lat": BASE_LAT + 0.01,
                    "dropoff_lng": BASE_LNG + 0.01,
                },
                headers={
                    "Authorization": f"Bearer {customer['token']}",
                    "Idempotency-Key": f"sim-{run_id}-{index}",
                },
            )
            response.raise_for_status()
            order_id = response.json()["id"]

            raw_body = json.dumps(
                {
                    "id": f"sim-{run_id}-evt-{index}",
                    "type": "payment.succeeded",
                    "data": {"order_id": order_id, "amount": total},
                }
            ).encode("utf-8")
            payment = client.post(
                "/api/payments/webhook",
                content=raw_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Signature": sign_webhook(raw_body, secret),
                },
            )
            payment.raise_for_status()

            accepted = client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "ACCEPTED"},
                headers={"Authorization": f"Bearer {restaurant['token']}"},
            )
            accepted.raise_for_status()
            ready = client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "READY"},
                headers={"Authorization": f"Bearer {restaurant['token']}"},
            )
            ready.raise_for_status()
            return order_id, customer["token"]

        def accept_rider_offers(rider: dict) -> list[str]:
            auth = {"Authorization": f"Bearer {rider['token']}"}
            offers_response = client.get(
                f"/api/riders/{rider['id']}/offers",
                headers=auth,
            )
            offers_response.raise_for_status()
            completed: list[str] = []
            for offer in offers_response.json().get("offers", []):
                accept = client.post(
                    f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                    headers=auth,
                )
                if accept.status_code == 409:
                    continue
                accept.raise_for_status()
                order_id = accept.json()["order_id"]
                pickup = client.post(
                    f"/api/orders/{order_id}/status",
                    json={"status": "PICKED_UP"},
                    headers=auth,
                )
                pickup.raise_for_status()
                delivered = client.post(
                    f"/api/orders/{order_id}/status",
                    json={"status": "DELIVERED"},
                    headers=auth,
                )
                delivered.raise_for_status()
                completed.append(order_id)
            return completed

        def accept_orders() -> None:
            rider_pool_size = min(2, len(riders))
            with ThreadPoolExecutor(max_workers=rider_pool_size) as pool:
                while time.monotonic() < deadline and not stop_acceptance.is_set():
                    if (
                        order_submission_done.is_set()
                        and len(accepted_order_ids) >= args.orders
                    ):
                        break
                    for completed_orders in pool.map(accept_rider_offers, riders):
                        accepted_order_ids.extend(completed_orders)
                    if (
                        len(accepted_order_ids) < args.orders
                        and not stop_acceptance.is_set()
                    ):
                        time.sleep(0.25)

        try:
            with ThreadPoolExecutor(max_workers=1) as acceptance_pool:
                acceptance_future = acceptance_pool.submit(accept_orders)
                try:
                    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                        for order_id, customer_token in pool.map(
                            place_pay_and_ready, range(args.orders)
                        ):
                            order_access[order_id] = customer_token
                    print(
                        f"Placed, paid, and marked READY: {len(order_access)} orders"
                    )
                    order_submission_done.set()
                    acceptance_future.result()
                finally:
                    stop_acceptance.set()
                    order_submission_done.set()
        finally:
            location_stop.set()
            location_thread.join(timeout=LOCATION_INTERVAL_SECONDS + 1)

        counts: dict[str, int] = {}
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            def read_order(item: tuple[str, str]) -> str:
                order_id, token = item
                response = client.get(
                    f"/api/orders/{order_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                return response.json()["status"]

            for status in pool.map(read_order, order_access.items()):
                counts[status] = counts.get(status, 0) + 1

    elapsed = round(time.monotonic() - started, 2)
    duplicate_assignments = len(accepted_order_ids) - len(set(accepted_order_ids))
    print(
        f"Completed {counts.get('DELIVERED', 0)}/{args.orders} orders in {elapsed}s; "
        f"location cycles={location_cycles}; double assignments={duplicate_assignments}"
    )
    if location_errors:
        raise SystemExit(f"Rider location simulation failed: {location_errors[0]}")
    if duplicate_assignments:
        raise SystemExit(f"Detected {duplicate_assignments} duplicate order assignments")
    if counts.get("DELIVERED", 0) != args.orders:
        raise SystemExit(
            f"Only {counts.get('DELIVERED', 0)}/{args.orders} orders were delivered "
            f"within {args.duration_seconds} seconds"
        )
    if elapsed > args.duration_seconds:
        raise SystemExit(
            f"Simulation took {elapsed}s, exceeding {args.duration_seconds}s"
        )


if __name__ == "__main__":
    main()
