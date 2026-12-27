# Tomato Live

Backend service for real-time food order dispatch, rider location tracking, and AI-assisted order support.

- **Live URL:** https://api-production-baa6e420.up.railway.app
- **API Docs (Swagger):** https://api-production-baa6e420.up.railway.app/docs

## Stack
- **API:** Python 3.12, FastAPI, Pydantic v2 (`/docs` built in)
- **Database:** PostgreSQL 16, SQLAlchemy 2 async, `asyncpg`, Alembic
- **Locations & Dispatch Queue:** Redis 7 GEO + Redis Streams (`dispatch:workers` consumer group)
- **Realtime:** Server-Sent Events (SSE) fed by Redis Pub/Sub
- **Deployment:** Docker Compose (`api` + `worker` + `postgres` + `redis`), Nginx

## Setup

1. Copy `.env.example` to `.env` and adjust secrets as needed.
2. Start all services:
   ```bash
   docker compose up --build
   ```
3. API docs are available at `http://localhost:8000/docs`.

### Environment Variables
| Variable | Description | Default |
|---|---|---|
| `DATABASE_URL` | Async PostgreSQL connection string | `postgresql+asyncpg://tomato:tomato@localhost:5432/tomato` |
| `REDIS_URL` | Redis connection string | `redis://localhost:6379/0` |
| `JWT_SECRET` | Secret key for signing JWTs | `dev-secret-change-in-prod` |
| `ADMIN_EMAIL` | Seeded admin email | `admin@tomato.live` |
| `ADMIN_PASSWORD` | Seeded admin password | `adminpass` |
| `WEBHOOK_SECRET` | HMAC-SHA256 secret for payment webhooks | `whsec_aiopen_r2_test` |
| `ENABLE_EVAL` | Enables `POST /api/eval/actors` when `true` | `false` |
| `LLM_API_KEY` | Optional OpenAI-compatible API key for `/api/support/ask` | `""` |
| `LLM_MODEL` | Model name for `/api/support/ask` | `gpt-4o-mini` |
| `RATE_LIMIT_ENABLED` | Enables Redis rate limiting on login & support | `true` |

## Request Bodies & Assumptions
- `POST /api/orders`: `{ "restaurant_id": int, "items": [{"name": str, "qty": int, "price": int}], "drop"?: {"lat": float, "lng": float} }` (defaults `drop` to the customer's stored location).
- `POST /api/orders/:id/status`: `{ "status": "ACCEPTED" | "READY" | "PICKED_UP" | "DELIVERED" | "CANCELLED" }`.
- `POST /api/riders/:id/location`: `{ "lat": float, "lng": float }`.
- **Cancellation rules:**
  - `PLACED -> CANCELLED`: customer (owner), restaurant (owner), or admin.
  - `ACCEPTED -> CANCELLED`: restaurant (owner) or admin.
  - `READY -> CANCELLED`: admin only (cancels pending offer / frees rider load).
- **ETA formula:** `travel_time = straight_line_km * 1.3 / 20 km/h`, assuming 15 minutes prep time.

## SSE Event Format (`GET /api/orders/:id/track`)
- `event: snapshot` -> `{"event": "snapshot", "order_id": 1, "status": "READY", "rider_id": 5, "rider_location": {"lat": 12.97, "lng": 77.59}, "eta": 18}`
- `event: location` -> `{"event": "location", "order_id": 1, "rider_id": 5, "lat": 12.975, "lng": 77.595, "ts": 1700000000.0, "eta": 16}`
- `event: status` -> `{"event": "status", "order_id": 1, "status": "PICKED_UP", "rider_id": 5, "eta": 12}`
- `event: ping` -> `{}` (every 15 seconds)

## Running Tests & Simulator
```bash
pytest -v
python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
```

## Walkthrough Answers

1. **How do you prevent double assignment?**
   The `orders` row lock (`SELECT ... FOR UPDATE`) serializes dispatch and accept, a partial unique index (`UNIQUE (order_id) ON offers WHERE status = 'PENDING'`) allows at most one pending offer per order, and a conditional update (`UPDATE riders SET load = load + 1 WHERE user_id = :r AND load < capacity`) plus a `CHECK (load >= 0 AND load <= capacity)` constraint caps rider load. All of it lives in PostgreSQL, so it holds across many concurrent workers.

2. **What if a rider accepts after the timeout?**
   Accept compares `expires_at` against the PostgreSQL database clock (`clock_timestamp()`) while holding the `order -> offer` locks. It returns `409` even if the sweeper has not run yet, and the sweeper frees the slot so the order is dispatched to the next rider.

3. **How do location writes scale?**
   100 riders pinging every 5 seconds is 20 writes/sec, and 5,000 riders is 1,000 writes/sec. Pings execute in a single Redis pipeline with zero PostgreSQL writes. To scale further, shard `riders:geo` and `riders:seen` by city or geohash region and scale the stateless API processes horizontally.
