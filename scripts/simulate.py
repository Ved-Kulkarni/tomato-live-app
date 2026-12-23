"""Load simulator: spawns 100 moving riders and 200 orders against a running Tomato Live server.

Requires:
    - API running with ENABLE_EVAL_HOOKS=true
    - RQ worker running (`python -m app.workers.dispatch_worker`)
    - PAYMENT_WEBHOOK_SECRET set in environment

Usage:
    PAYMENT_WEBHOOK_SECRET=your-secret python -m scripts.simulate --base-url http://localhost:8000
"""

import argparse
import hashlib
import hmac
import json
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor

import httpx


def sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = int(time.time())
    digest = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={digest}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=50)
    args = parser.parse_args()

    secret = os.getenv("PAYMENT_WEBHOOK_SECRET", "")
    if not secret:
        raise SystemExit("PAYMENT_WEBHOOK_SECRET environment variable is required")

    base = args.base_url.rstrip("/")
    start = time.time()

    with httpx.Client(base_url=base, timeout=15.0) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": args.riders,
                "restaurants": args.restaurants,
                "customers": args.customers,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
        actors.raise_for_status()
        data = actors.json()
        riders = data["riders"]
        restaurants = data["restaurants"]
        customers = data["customers"]
        print(f"Created {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        def place_pay_ready(i: int) -> str:
            cust = customers[i % len(customers)]
            rest = restaurants[i % len(restaurants)]
            total = 200.0
            with httpx.Client(base_url=base, timeout=15.0) as c:
                order = c.post(
                    "/api/orders",
                    json={
                        "restaurant_id": rest["id"],
                        "total": total,
                        "restaurant_lat": 12.9716 + random.uniform(-0.01, 0.01),
                        "restaurant_lng": 77.5946 + random.uniform(-0.01, 0.01),
                        "dropoff_lat": 12.9716 + random.uniform(-0.02, 0.02),
                        "dropoff_lng": 77.5946 + random.uniform(-0.02, 0.02),
                    },
                    headers={
                        "Authorization": f"Bearer {cust['token']}",
                        "Idempotency-Key": f"sim-order-{i}-{int(start)}",
                    },
                )
                order.raise_for_status()
                order_id = order.json()["id"]

                raw = json.dumps(
                    {
                        "id": f"sim-evt-{i}-{int(start)}",
                        "type": "payment.succeeded",
                        "data": {"order_id": order_id, "amount": total},
                    }
                ).encode("utf-8")
                pay = c.post(
                    "/api/payments/webhook",
                    content=raw,
                    headers={
                        "Content-Type": "application/json",
                        "X-Signature": sign_webhook(raw, secret),
                    },
                )
                pay.raise_for_status()

                ready = c.post(
                    f"/api/orders/{order_id}/status",
                    json={"status": "READY"},
                    headers={"Authorization": f"Bearer {rest['token']}"},
                )
                ready.raise_for_status()
                return order_id

        with ThreadPoolExecutor(max_workers=10) as pool:
            order_ids = list(pool.map(place_pay_ready, range(args.orders)))
        print(f"Placed, paid, and marked READY: {len(order_ids)} orders")

        # Move riders slightly and accept any pending offers
        accepted = 0
        for r in riders:
            client.post(
                f"/api/riders/{r['id']}/location",
                json={
                    "lat": 12.9716 + random.uniform(-0.01, 0.01),
                    "lng": 77.5946 + random.uniform(-0.01, 0.01),
                },
                headers={"Authorization": f"Bearer {r['token']}"},
            )
            offers_res = client.get(
                f"/api/riders/{r['id']}/offers",
                headers={"Authorization": f"Bearer {r['token']}"},
            )
            if offers_res.status_code == 200:
                for off in offers_res.json().get("offers", []):
                    acc = client.post(
                        f"/api/riders/{r['id']}/offers/{off['offer_id']}/accept",
                        headers={"Authorization": f"Bearer {r['token']}"},
                    )
                    if acc.status_code == 200:
                        accepted += 1

    elapsed = round(time.time() - start, 2)
    print(f"Accepted {accepted} offers in {elapsed}s")


if __name__ == "__main__":
    main()
