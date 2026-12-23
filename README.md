# Tomato Live — Order Dispatch & Live Tracking Backend

Backend for food delivery dispatch, live rider tracking, signed payment webhooks, and grounded local AI support. Built as a simple, explainable **modular monolith** with zero paid external services.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for system diagram, data model, and trade-offs.
See [HACKATHON_VIVA.md](./HACKATHON_VIVA.md) for walkthrough Q&A.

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
| **M2** Order state machine + `Idempotency-Key` | Done & tested | `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` + cancellation rules |
| **M3** Rider locations, 60s offline, PostGIS query | Done & tested | In-place updates; real PostGIS `ST_DWithin`/`ST_Distance` on Postgres |
| **M4** Async dispatch (Redis/RQ, 30s timeout, locking) | Done & tested | `Order → Offer → Rider` row locks + partial unique index |
| **M5** Live tracking (SSE + estimated ETA) | Done & tested | Redis Pub/Sub + `estimated_straight_line_25kmh` |
| **M6** Signed payment webhook (HMAC, replay, idempotent) | Done & tested | Raw body bytes, ±300s timestamp window, `payment_events` PK |
| **M7** AI support (`POST /api/support/ask`) | Done & tested | Local Ollama + 3 DB tools + delay reason classification; `503` if Ollama down |
| **G2** Load simulator (`scripts/simulate.py`) | Ready | 100 riders / 200 orders; run once local Postgres + Redis are up |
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
Edit `.env` with your local `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`, and `PAYMENT_WEBHOOK_SECRET`.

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
Open Swagger docs at: `http://localhost:8000/docs`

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
# Automated test suite (33 tests)
pytest -v

# Load simulator (requires running API + Redis + RQ worker)
PAYMENT_WEBHOOK_SECRET=your-secret python -m scripts.simulate --base-url http://localhost:8000
```

---

## Required API Endpoints

- `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`
- `POST /api/orders` (requires `Idempotency-Key` header)
- `GET /api/orders/:id`
- `POST /api/orders/:id/status`
- `GET /api/orders/:id/track` (SSE)
- `POST /api/riders/:id/location`
- `GET /api/riders/nearby`
- `GET /api/riders/:id/offers`
- `POST /api/riders/:id/offers/:offerId/accept`
- `POST /api/payments/webhook` (header `X-Signature: t=<unix>,v1=<hex HMAC-SHA256>`)
- `POST /api/support/ask`
- `POST /api/eval/actors` (enabled when `ENABLE_EVAL_HOOKS=true`)
- `GET /health`, `GET /docs`

---

## Environment Variables (`.env.example`)
See [`.env.example`](./.env.example). Never commit `.env` or real secrets.

---

## Known Limitations & Deployment Notes
- **ETA** is a straight-line distance estimate at an assumed `25 km/h` city speed, not live traffic routing.
- **Local Ollama** cannot run on free cloud hosting tiers. When Ollama is unreachable, `POST /api/support/ask` returns `503 LLM_UNAVAILABLE` instead of fabricating answers; all other endpoints keep working.
- **Free-tier hosting:** Render free Postgres expires after 30 days (too short for long evaluations). **Neon** free Postgres (with PostGIS) does not expire.
- **Unit tests** currently run on SQLite for fast local execution; PostgreSQL `FOR UPDATE` row locks and PostGIS GiST SQL are active automatically whenever `DATABASE_URL` points to PostgreSQL.

---

## AI Usage Log
- Built step-by-step with Antigravity AI coding assistant acting as mentor and pair programmer.
- Every module was generated incrementally in 8 phases (`auth`, `orders`, `riders`, `dispatch`, `payments`, `tracking`, `ai_support`, `docs/scripts`), reviewed, explained, and verified with `pytest` at each phase.
- All runtime AI features in this backend (`POST /api/support/ask`) use **local Ollama** only — zero paid LLM API calls.
