# Tomato Live — Order Dispatch & Live Tracking Backend

Backend for food delivery dispatch, live rider tracking, signed payment webhooks, and grounded local AI support. Built as a simple, explainable **modular monolith** with zero paid external services.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for system diagram, data model, and trade-offs.

---

## Tech Stack (Zero Paid Services)
- **API:** Python + FastAPI + Pydantic (OpenAPI docs at `/docs`)
- **Database:** PostgreSQL + PostGIS (GiST spatial index) + SQLAlchemy
- **Auth:** JWT (`PyJWT`) + `bcrypt`
- **Queue & Realtime:** Redis + RQ (`SimpleWorker`) + Redis Pub/Sub + SSE
- **AI Support:** Local Ollama (`/api/chat` with tool calling via `httpx`)
- **Tests:** Pytest + HTTPX

---

## Feature Status

| Requirement | Status | Notes |
|---|---|---|
| **M1** Auth, roles, validation, consistent errors | Done & tested | `customer`, `restaurant`, `rider`, `admin` |
| **M2** Order state machine + `Idempotency-Key` | Done & tested | `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`; restaurant acceptance requires successful payment |
| **M3** Rider locations, 60s offline, PostGIS query | Implemented; SQLite-tested | In-place updates; PostGIS `ST_DWithin`/`ST_Distance` is enabled on PostgreSQL but was not verified locally |
| **M4** Async dispatch (Redis/RQ, 30s timeout, locking) | Implemented; flow-tested | Capacity-reserved nearest-rider offers and timeout retries; PostgreSQL row-lock race test skipped on SQLite |
| **M5** Live tracking (SSE + estimated ETA) | Done & tested | Redis Pub/Sub + `estimated_straight_line_25kmh` |
| **M6** Signed payment webhook (HMAC, replay, idempotent) | Done & tested | Raw body bytes, ±300s timestamp window; payment succeeds before restaurant acceptance |
| **M7** AI support (`POST /api/support/ask`) | Done & tested | Grounded where/why answers and delay classifications use database tools directly; other questions use local Ollama |
| **G1** Dispatch race integration test | Added; PostgreSQL-only test skipped locally | Parallel rider-acceptance race test requires PostgreSQL row locks |
| **G2** Load simulator (`scripts/simulate.py`) | Verified locally | 100 riders / 300 delivered orders in 14.02 seconds on SQLite; 3 location cycles, 0 duplicate assignments. PostgreSQL/PostGIS load remains unverified. |
| **Bonus** Route batching + surge-aware dispatch | Implemented & tested | During high ready-order demand, compatible nearby dropoffs may be offered to the same rider, subject to capacity |
| **Bonus** Rate limiting | Implemented & tested | Redis fixed-window limits by IP and verified user on auth, order, rider, payment-webhook, and support write endpoints; enabled by default |
| Eval hooks (`eval/actors`, `riders/:id/offers`, webhook) | Done & tested | Controlled by `ENABLE_EVAL_HOOKS` & `PAYMENT_WEBHOOK_SECRET` |

---

## Local Setup

### 1. Install system tools (macOS)
```bash
brew install redis ollama postgis
```

### 2. Python environment
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```
Edit `.env` with your local `DATABASE_URL`, `REDIS_URL`, and a long random `JWT_SECRET`.
For a local demo, set `ENABLE_EVAL_HOOKS=true`. The webhook test secret in `.env.example`
is `whsec_aiopen_r2_test`; use a private random secret instead for a real deployment.

### 3. Initialize database (+ optional demo users)
```bash
python -m scripts.init_db --seed
```

### 4. Start services (separate terminals)
```bash
# Terminal 1: API server
uvicorn app.main:app --reload --port 8000

# Terminal 2: Async dispatch worker (Redis must be running)
python -m app.workers.dispatch_worker

# Terminal 3 (optional, for AI support): Local LLM
ollama pull qwen2.5:1.5b
ollama serve
```
Open the basic UI at `http://localhost:8000` or Swagger at `http://localhost:8000/docs`.

### Browser walkthrough

1. **1. Setup → Create Demo Users**.
2. **2. Place Order**: choose an item, set the total, then click **Place Order**.
3. Click **Demo Pay** and wait for payment to show `SUCCEEDED`.
4. **3. Restaurant**: click **Accept Order**, then **Mark Ready**.
5. **4. Rider**: click **Check Offers**, **Accept Offer**, then **Update Rider Location**.
6. **Order Tracking**: click **Start Live Tracking** to see rider coordinates and estimated ETA update. The blue rider marker appears beside the restaurant at **Picked Up** and beside the customer at **Delivered**.
7. **5. Delivery**: click **Picked Up**, then **Delivered**. The status should finish at `DELIVERED`.
**Optional — Tomato Support**: while an order is active, ask **Where is my order?** or **Why is it late?** in the support panel.

The demo-payment route is available only while `ENABLE_EVAL_HOOKS=true`; it changes the payment
status but leaves the order `PLACED` so the restaurant still has to accept it.

---

## Demo / Test Logins (after `init_db --seed`)

| Role | Email | Password |
|---|---|---|
| Customer | `customer@example.com` | `demo1234` |
| Restaurant | `restaurant@example.com` | `demo1234` |
| Rider | `rider@example.com` | `demo1234` |
| Admin | `admin@example.com` | `demo1234` |

*(Or use `POST /api/eval/actors` when `ENABLE_EVAL_HOOKS=true`.)*

---

## Running Tests & Simulator

```bash
# Automated test suite
pytest -q

# Load simulator (requires running API + Redis + RQ worker)
python -m scripts.simulate --base-url http://127.0.0.1:8000
```

---

## Vercel Hosting

Vercel can serve the FastAPI app and the basic frontend from this repository. Before enabling order dispatch, configure remote services:

- `DATABASE_URL`: hosted PostgreSQL with PostGIS, in SQLAlchemy format such as `postgresql+psycopg://...`
- `REDIS_URL`: hosted Redis URL (`rediss://` is supported)
- `JWT_SECRET`: a private random value
- `PAYMENT_WEBHOOK_SECRET`: the webhook signing key
- `RATE_LIMIT_ENABLED=true`
- `ENABLE_EVAL_HOOKS=false` for production; turn it on only for a controlled demo that needs the setup/demo-payment buttons
- `GROQ_API_KEY`: optional, for general AI questions; order status and delay questions use database-backed answers

The API enqueues dispatch work in RQ. Vercel Functions do not run the existing RQ worker as a persistent process, so the worker must run separately (for example as a Vercel Daemon, subject to plan quotas, or on a worker host). Configure that worker with the same `DATABASE_URL` and `REDIS_URL` as the API. Do not deploy the API without a reachable database, Redis, and worker if you expect order dispatch and live tracking to work.

Import the repository into Vercel with the repository root as the project root, add the environment variables in the Vercel dashboard, then deploy. The function timeout and Mumbai region are configured in [`vercel.json`](./vercel.json).

---

## Required API Endpoints

- `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`
- `POST /api/orders` (requires `Idempotency-Key` header)
- `GET /api/orders/:id`
- `POST /api/orders/:id/status`
- `GET /api/orders/:id/track` (SSE)
- `GET /api/riders/:id/offers`
- `POST /api/riders/:id/offers/:offerId/accept`
- `POST /api/riders/:id/location`
- `GET /api/riders/nearby`
- `POST /api/payments/webhook` (header `X-Signature: t=<unix>,v1=<hex HMAC-SHA256>`)
- `POST /api/support/ask`
- `POST /api/eval/actors` (enabled when `ENABLE_EVAL_HOOKS=true`)
- `POST /api/eval/orders/:id/demo-payment` (local demo only; enabled with eval hooks)
- `GET /health`, `GET /docs`

---

## Environment Variables (`.env.example`)
See [`.env.example`](./.env.example). Never commit `.env` or real secrets.

---

## Known Limitations & Deployment Notes
- **ETA** is a straight-line distance estimate at an assumed `25 km/h` city speed, not live traffic routing.
- **Local Ollama** cannot run on free cloud hosting tiers. Grounded “where is my order?” and “why is it late?” questions use verified database tool results directly; other support questions return `503 LLM_UNAVAILABLE` if Ollama is unreachable.
- **Free-tier hosting:** Render free Postgres expires after 30 days (too short for long evaluations). **Neon** free Postgres (with PostGIS) does not expire.
- **Unit tests** currently run on SQLite for fast local execution; PostgreSQL `FOR UPDATE` row locks and PostGIS GiST SQL are active automatically whenever `DATABASE_URL` points to PostgreSQL.
- **Rate limits** use Redis fixed windows (default 60 seconds): register 10, login 20, order creation 30, order status 300, rider location 120, offer acceptance 300, support 20, and payment webhook 600 requests per minute. Authenticated requests are bucketed by verified user and client IP; unauthenticated requests are bucketed by IP. Excess requests return `429 RATE_LIMIT_EXCEEDED`. If Redis is unavailable, rate-limited requests return `503 RATE_LIMITER_UNAVAILABLE` rather than bypassing the protection.

---

## AI Usage Log
- Built step-by-step with Antigravity AI coding assistant acting as mentor and pair programmer.
- Every module was generated incrementally in 8 phases (`auth`, `orders`, `riders`, `dispatch`, `payments`, `tracking`, `ai_support`, `docs/scripts`), reviewed, explained, and verified with `pytest` at each phase.
- All runtime AI features in this backend (`POST /api/support/ask`) use **local Ollama** only — zero paid LLM API calls.
