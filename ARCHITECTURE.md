# Tomato Live — Architecture

## System Diagram

```mermaid
flowchart LR
    Client["Customers / Restaurants / Riders / Evaluators"]
    API["FastAPI API (uvicorn)"]
    Worker["Dispatch Worker (stream consumer + 1s sweeper)"]
    PG[("PostgreSQL 16 (Source of Truth)")]
    Redis[("Redis 7 (GEO, Streams, Pub/Sub, Rate Limit)")]
    LLM["OpenAI-compatible LLM (optional)"]

    Client -->|HTTP + JWT / SSE| API
    API -->|Orders, Offers, Events, Idempotency| PG
    API -->|GEOADD / ZADD / PUBLISH / XADD / INCR| Redis
    API -->|Tool-calling| LLM
    Redis -->|XREADGROUP dispatch:stream| Worker
    Worker -->|FOR UPDATE SKIP LOCKED / Offers / Sweeper| PG
    Redis -->|Pub/Sub order:id| API
```

## Process Split (One Codebase, Two Processes)
- **`api` (`app/main.py`)**: Stateless HTTP + SSE server. Handles auth, order creation, state transitions, signed webhooks, location pings, AI support, and SSE streaming. Never runs dispatch inside an HTTP request.
- **`worker` (`app/worker.py`)**: Async background worker running:
  1. **Redis Streams consumer (`dispatch:workers` group on `dispatch:stream`)**: Reads `READY` order IDs and dispatches offers concurrently.
  2. **1-second sweeper (`sweep_once`)**: Expires overdue offers (`> 30s`), re-enqueues due `READY` orders, and removes riders silent for `> 60s` from `riders:geo` and `riders:seen`.

## Data Model (PostgreSQL 16)
| Table | Key Columns & Constraints |
|---|---|
| `users` | `id`, `role` (`customer`, `restaurant`, `rider`, `admin`), `email` (unique), `password_hash`, `lat`, `lng` |
| `restaurants` | `user_id` (PK/FK), `name`, `lat`, `lng` |
| `riders` | `user_id` (PK/FK), `capacity`, `load`, `CHECK (load >= 0 AND load <= capacity)` |
| `orders` | `id`, `customer_id`, `restaurant_id`, `items` (JSONB), `total` (int), `status`, `payment_status`, `rider_id`, `drop_lat`, `drop_lng`, `next_dispatch_at`, `promised_at`, `accepted_at` |
| `offers` | `id`, `order_id`, `rider_id`, `status` (`PENDING`, `ACCEPTED`, `EXPIRED`, `CANCELLED`), `expires_at`, partial unique index `UNIQUE (order_id) WHERE status = 'PENDING'` |
| `order_events` | `id`, `order_id`, `type`, `actor`, `at` |
| `idempotency_keys` | `id`, `customer_id`, `key`, `request_hash`, `response` (JSONB), `UNIQUE (customer_id, key)` |
| `webhook_events` | `event_id` (PK), `created_at` |

## Key Design Decisions & Trade-offs
1. **Redis Streams + 1s Sweeper instead of Kafka/Celery:**
   - Keeps deployment lightweight (single Redis instance for GEO, queue, Pub/Sub, and rate limiting).
   - The 1-second PostgreSQL sweeper guarantees recovery if a stream message is dropped or a worker restarts.
2. **PostgreSQL as Single Source of Truth for Assignment:**
   - Redis `GEOSEARCH` only *suggests* nearby online candidates. PostgreSQL enforces correctness via `SELECT ... FOR UPDATE SKIP LOCKED`, `uq_offers_order_pending` partial unique index, atomic `UPDATE riders SET load = load + 1 WHERE load < capacity`, and `order -> offer -> rider` lock ordering.
3. **Zero-DB-Write Location Pings & Connection-Free SSE:**
   - `POST /api/riders/{id}/location` runs a single Redis pipeline (`GEOADD`, `ZADD`, `PUBLISH`) with zero PostgreSQL reads/writes.
   - `GET /api/orders/{id}/track` subscribes to Redis Pub/Sub first, loads the initial snapshot, closes its DB session before streaming begins, and sends 15-second heartbeats.
4. **Grounded AI Support:**
   - Tool-calling (`get_order`, `get_order_timeline`, `get_rider_location`) is scoped to the JWT user's order; `status` and `eta` in the JSON response always come from the database, with deterministic template fallback if the LLM fails or contradicts the DB status.
