# Tomato Live — Architecture

Modular monolith: **one repository, one FastAPI app, one PostgreSQL+PostGIS DB, one Redis instance, one RQ worker process.**

---

## System Diagram

```mermaid
flowchart LR
    Client["Customer / Restaurant / Rider"] -->|HTTP / JWT| API["FastAPI App (app/main.py)"]
    Pay["Payment Provider"] -->|Signed Webhook| API
    API -->|SQL / Row Locks| DB[("PostgreSQL + PostGIS")]
    API -->|Enqueue dispatch job| Redis[("Redis Queue + Pub/Sub")]
    Redis -->|Dequeue| Worker["RQ SimpleWorker (dispatch_worker.py)"]
    Worker -->|Find nearest rider / create offer| DB
    Worker -->|30s expiry job| Redis
    API -->|Publish updates| Redis
    Redis -->|Subscribe| SSE["SSE Stream /api/orders/:id/track"]
    SSE -->|Live status + location + ETA| Client
    API -->|Tool calling via HTTP| Ollama["Local Ollama LLM"]
```

---

## Data Model

| Table | Purpose | Key Constraints / Indexes |
|---|---|---|
| `users` | Accounts for all 4 roles | `email` UNIQUE, `CHECK (role IN ('customer','restaurant','rider','admin'))` |
| `orders` | Order lifecycle & stage timestamps | `UNIQUE(customer_id, idempotency_key)`, `CHECK` on `status`, `payment_status`, `total >= 0` |
| `riders` | Current GPS & capacity (1 row per rider) | `user_id` PK/FK, `CHECK (capacity >= 1)`, `last_seen_at` index, PostGIS GiST index on `(lng, lat)` |
| `dispatch_offers` | 30-second rider offers | `UNIQUE(order_id, rider_id)`, **partial unique index** `UNIQUE(order_id) WHERE status = 'ACCEPTED'` |
| `payment_events` | Webhook replay protection | `event_id` PK |

---

## Dispatch & Concurrency Safety

1. Payment webhook verifies the signed raw body and marks the payment succeeded. The order remains `PLACED` until the restaurant accepts it; only then can the restaurant mark it `READY`.
2. Restaurant marks order `READY` → API commits status and **enqueues** `dispatch_order_job(order_id)` to Redis/RQ (never runs dispatch inside the HTTP request).
3. Worker queries PostGIS (`ST_DWithin` + `ST_Distance`) for the nearest **online** rider (`last_seen_at >= now - 60s`) with room for active orders and pending offers, excluding riders already offered this order. A rider row lock reserves capacity while the offer is created.
4. Worker creates a `DispatchOffer` with `expires_at = now + 30s` and schedules `expire_offer_job` 30 seconds later. If capacity is temporarily unavailable, it retries dispatch on a bounded schedule.
5. When a rider calls `POST /api/riders/:id/offers/:offerId/accept`, we execute inside one transaction with **fixed-order row locks** (`Order → Offer → Rider`, `SELECT ... FOR UPDATE`):
   - Rejects if offer is not `PENDING` or `expires_at <= now` (`409 OFFER_EXPIRED`).
   - Rejects if order already has a rider (`409 ORDER_ALREADY_ASSIGNED`).
   - Rejects if `active_orders >= rider.capacity` (`409 RIDER_AT_CAPACITY`).
   - Marks offer `ACCEPTED`, assigns `order.rider_id`, expires sibling pending offers.
   - Partial unique index `uq_offers_one_accepted_per_order` guarantees at most one winner even under unexpected bugs.

---

## Key Design Trade-offs

| Decision | Chosen | Alternative Rejected | Why |
|---|---|---|---|
| Architecture | Modular monolith | Microservices | Simpler to run, debug, and explain; zero network hops between modules |
| Geospatial | PostGIS (`ST_DWithin` + GiST) | Redis GEO | Keeps riders, orders, and capacity joins in one ACID database |
| Location storage | Update rider row in place | Append-only ping table | 1 row per rider; avoids 1.7M+ rows/day bloat for 100 riders @ 5s pings |
| Queue | Redis + RQ (`SimpleWorker`) | Celery / Kafka | Far simpler; `SimpleWorker` avoids macOS `fork()` crashes |
| Live tracking | SSE + Redis Pub/Sub | WebSockets | Tracking is one-way (server → client); SSE works over plain HTTP |
| AI support | Local Ollama + raw `httpx` | Paid APIs / LangChain | Zero cost, zero external data leaks, transparent 35-line tool loop |

---

## Scaling Notes (50,000 orders/day)
- **50,000 orders/day ≈ 0.6 orders/sec average**, ~5–10 orders/sec at dinner peak — easily handled by one FastAPI instance + Postgres + Redis.
- **Location writes:** Updating `riders` in place keeps the table size constant (O(active riders)), not growing forever.
- **Next bottlenecks to optimize later:** Move high-frequency 5s pings to Redis GEO with periodic Postgres flush; run multiple RQ worker processes; add PgBouncer connection pooling; add route-based batching (2 orders per rider) and surge pricing.
