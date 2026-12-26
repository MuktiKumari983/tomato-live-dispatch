# Tomato Live Dispatch

FastAPI + async SQLAlchemy + PostgreSQL + Redis scaffold for a live food-delivery dispatch system (Tomato Live) with order lifecycle, signed payment webhooks, rider dispatch, live tracking (SSE), and grounded support answers.

## Stack
- FastAPI (`/docs` enabled)
- SQLAlchemy (async) + asyncpg
- PostgreSQL
- Redis (queue + GEO + pub/sub + online TTL)
- Alembic migrations
- Docker Compose (`api`, `worker`, `postgres`, `redis`)

## Setup

### Docker (recommended)
```powershell
docker compose up --build
```

Services:
- API: http://localhost:8000
- Docs: http://localhost:8000/docs
- Postgres: localhost:5432
- Redis: localhost:6379

The API container runs `alembic upgrade head` on startup. The worker runs `python -m worker.dispatch`.

### Local (manual)
1. Create venv and install deps:
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```
2. Copy `.env.example` to `.env` (or set env vars) and start Postgres/Redis.
3. Run migrations and API:
```powershell
alembic upgrade head
uvicorn app.main:app --reload
```
4. Run dispatch worker:
```powershell
python -m worker.dispatch
```

## Environment Flags / Config
- `DATABASE_URL` (default: `postgresql+asyncpg://postgres:postgres@postgres:5432/dispatch`)
- `REDIS_URL` (default: `redis://redis:6379/0`)
- `JWT_SECRET` (JWT signing secret)
- `EVAL_MODE` (`true`/`false`) - enables `POST /api/eval/actors` when `true` (dev/eval only)
- `WEBHOOK_SECRET` - HMAC secret for payment webhook signature verification
- `AVG_CITY_SPEED_KMH` - average speed used for ETA calculation (default `25.0`)
- `OPENAI_API_KEY` (optional) - enables LLM tool-calling support answers; if unset, deterministic grounded fallback is used
- `OPENAI_MODEL` (default `gpt-4o-mini`)
- `OPENAI_BASE_URL` (default `https://api.openai.com/v1`)
- `WEBHOOK_TOLERANCE_SECONDS` (default `300`)

See `.env.example` for the full list.

## Core API (scaffold)
- `POST /api/auth/register`, `POST /api/auth/login`
- `POST /api/orders` (requires `Idempotency-Key`; duplicate key returns existing order)
- `GET /api/orders/{order_id}` (response includes `id`, `status`, `total`)
- `POST /api/orders/{order_id}/status` (strict state machine)
- `POST /api/payments/webhook` (raw-body HMAC verification + idempotent event dedupe)
- `POST /api/riders/{rider_id}/location`
- `GET /api/riders/{rider_id}/offers` -> `{"offers":[{"offer_id","order_id"}]}`
- `POST /api/riders/{rider_id}/offers/{offer_id}/accept`
- `GET /api/orders/{order_id}/track` (SSE)
- `POST /api/support/ask` (grounded support answer)
- `POST /api/eval/actors` (only when `EVAL_MODE=true`)

OpenAPI docs: `GET /docs` (Swagger UI), `GET /openapi.json`.

## Payment Webhook Signature
Header:
`X-Signature: t=<unix_ts>,v1=<hex_hmac_sha256>`

Signature is computed over:
`"<t>.<raw_request_body>"` using `WEBHOOK_SECRET`.

The endpoint rejects malformed/forged/stale signatures and dedupes by `payment_events.event_id`.

## SSE Tracking Contract (GET /api/orders/{order_id}/track)
- Auth: JWT required
- Access: order owner customer, assigned rider, restaurant owner (if linked), or admin
- Content-Type: `text/event-stream`
- Events:
  - `event: tracking` with JSON data payload
  - keepalive comments (`: keepalive`) when idle

Initial snapshot payload shape:
```json
{
  "type": "snapshot",
  "order_id": "...",
  "status": "READY",
  "total": 199.0,
  "rider_location": {"lat": 12.97, "lng": 77.59},
  "eta_minutes": 8
}
```

Streaming updates include:
- status changes (published by status endpoint)
- rider location pings (published by rider location endpoint)
- refreshed status, `rider_location`, and computed `eta_minutes`

ETA is computed with Haversine distance using `AVG_CITY_SPEED_KMH`:
- `ACCEPTED`/`READY` -> ETA to pickup
- `PICKED_UP` -> ETA to dropoff
- otherwise/unavailable coordinates -> `null`

## Support Endpoint (POST /api/support/ask)
Request:
```json
{"order_id":"...","question":"Where is my order?"}
```

Response:
```json
{
  "order_id":"...",
  "delay_reason":"NO_RIDER_AVAILABLE",
  "answer":"...",
  "facts":{
    "order_snapshot": {...},
    "live_eta": {...},
    "delay_classification": {...}
  }
}
```

The answer is grounded strictly on deterministic tool outputs from DB/Redis state (`get_order_snapshot`, `get_live_eta`, `classify_delay_reason`). No invented status/rider/ETA.

## Simulation / Tests

### Race/behavior tests
```powershell
pytest -q
```

Covered in `tests/test_dispatch_races.py`:
- concurrent accept on same offer/order -> one 200, others 409, no double assignment
- rider capacity rejects extra concurrent accepts
- expired offer accept -> 409 and offer marked expired
- duplicate order with same Idempotency-Key -> same order ID
- forged/stale/replayed webhook -> rejected/idempotent; payment marked paid once

### Simulation script
Starts from eval actors (`POST /api/eval/actors`, requires `EVAL_MODE=true`) and simulates load:
```powershell
$env:BASE_URL="http://localhost:8000"
$env:WEBHOOK_SECRET="dev-webhook-secret"
python scripts/simulate.py
```

The script creates 200 orders and 100 moving riders (5s pings), transitions orders through payment + READY, simulates accepts, and samples SSE ETA.

## Walkthrough (Brief)

### 1) How double-assignment is prevented under concurrent accept
`POST /api/riders/{rider_id}/offers/{offer_id}/accept` runs in a single DB transaction and locks rows with `SELECT ... FOR UPDATE` (offer, order, rider). It re-checks offer state, expiry, order-unassigned condition (active assignment), and rider capacity before writing. It then atomically marks the offer accepted, inserts the active assignment, and expires competing offers. The DB also enforces `uq_assignments_one_active_per_order` (partial unique index on active assignments) as a final guard.

### 2) What happens if a rider accepts after timeout
The accept endpoint rejects expired offers (`now() >= expires_at`) with `409` and marks the offer `EXPIRED`. The dispatch worker reaper periodically expires pending offers past TTL and re-queues `READY`/unassigned orders so dispatch can try the next nearest eligible rider.

### 3) How Redis GEO location tracking scales (and production evolution)
Current design uses Redis GEO (`GEOADD`/`GEOSEARCH`) for proximity lookup, a per-rider online TTL key (`rider:online:{rider_id}`) for liveness, and Redis Pub/Sub for lightweight tracking fanout. This keeps hot-path location updates fast and off the primary DB. For production, evolve to sharded Redis/KeyDB, durable event streams (Kafka/Redis Streams) for replayable tracking, batched location writes, geo-cell indexing/service partitioning by city, and persistent trip history in an OLAP/time-series store.
