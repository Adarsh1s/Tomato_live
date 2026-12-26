import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.config import settings
from app.db import AsyncSessionLocal, Base, engine
from app.dispatch.service import dispatch_order, sweep_once
from app.main import app, seed_admin
from app.models import Offer, Order, Rider
from app.redis import RIDERS_GEO_KEY, RIDERS_SEEN_KEY, close_redis, get_redis


async def _services_available() -> bool:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        redis = get_redis()
        await redis.ping()
        return True
    except Exception:
        return False


@pytest_asyncio.fixture(scope="function")
async def integration_env():
    if not await _services_available():
        if os.environ.get("REQUIRE_INTEGRATION") == "true":
            pytest.fail("PostgreSQL or Redis is not reachable")
        pytest.skip("PostgreSQL/Redis not running locally")

    settings.enable_eval = True
    settings.rate_limit_enabled = False
    await engine.dispose()

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
        # Re-create partial unique index if create_all didn't (SQLAlchemy Index handles it, just in case)

    await seed_admin()
    redis = get_redis()
    await redis.flushdb()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client

    await close_redis()
    await engine.dispose()


def _sign_webhook(payload: dict, ts: int | None = None, secret: str | None = None) -> tuple[bytes, str]:
    t = ts if ts is not None else int(time.time())
    raw = json.dumps(payload).encode("utf-8")
    sec = (secret or settings.webhook_secret).encode("utf-8")
    sig = hmac.new(sec, f"{t}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"


@pytest.mark.asyncio
async def test_idempotency_parallel_creates(integration_env: httpx.AsyncClient):
    client = integration_env
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"restaurants": 1, "customers": 1, "riders": 0},
        )
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    idem_key = f"idem-{uuid.uuid4()}"
    body = {"restaurant_id": rest["id"], "items": [{"name": "Pizza", "qty": 2, "price": 250}]}
    headers = {"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key}

    responses = await asyncio.gather(
        *[client.post("/api/orders", json=body, headers=headers) for _ in range(20)]
    )
    assert all(r.status_code == 201 for r in responses)
    order_ids = {r.json()["id"] for r in responses}
    assert len(order_ids) == 1
    assert responses[0].json()["total"] == 500

    # Different body with same key -> 422
    diff_body = {"restaurant_id": rest["id"], "items": [{"name": "Burger", "qty": 1, "price": 100}]}
    diff_resp = await client.post("/api/orders", json=diff_body, headers=headers)
    assert diff_resp.status_code == 422

    # Missing header -> 400
    no_hdr = await client.post(
        "/api/orders",
        json=body,
        headers={"Authorization": f"Bearer {cust['token']}"},
    )
    assert no_hdr.status_code == 400


@pytest.mark.asyncio
async def test_webhook_and_state_machine(integration_env: httpx.AsyncClient):
    client = integration_env
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "restaurants": 1,
                "customers": 1,
                "riders": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    assert actors["riders"][0]["capacity"] == 2
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]

    order = (
        await client.post(
            "/api/orders",
            json={"restaurant_id": rest["id"], "items": [{"name": "Pasta", "qty": 1, "price": 300}]},
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "k1"},
        )
    ).json()
    oid = order["id"]

    # Accept before payment -> 409
    r_unpaid = await client.post(
        f"/api/orders/{oid}/status",
        json={"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )
    assert r_unpaid.status_code == 409

    # Forged signature -> 401
    raw, bad_sig = _sign_webhook({"event_id": "e1", "order_id": oid, "amount": 300}, secret="wrong")
    assert (
        await client.post("/api/payments/webhook", content=raw, headers={"X-Webhook-Signature": bad_sig})
    ).status_code == 401

    # Stale timestamp -> 401
    raw, stale_sig = _sign_webhook(
        {"event_id": "e1", "order_id": oid, "amount": 300}, ts=int(time.time()) - 400
    )
    assert (
        await client.post("/api/payments/webhook", content=raw, headers={"X-Webhook-Signature": stale_sig})
    ).status_code == 401

    # Valid webhook using exact brief payload & X-Signature header -> 200
    raw, good_sig = _sign_webhook(
        {"id": "e1", "type": "payment.succeeded", "data": {"order_id": oid, "amount": 300}}
    )
    assert (
        await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": good_sig})
    ).status_code == 200

    # Duplicate event_id -> 200 duplicate
    dup = await client.post("/api/payments/webhook", content=raw, headers={"X-Signature": good_sig})
    assert dup.status_code == 200
    assert dup.json()["duplicate"] is True

    # Customer cannot accept -> 403
    assert (
        await client.post(
            f"/api/orders/{oid}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {cust['token']}"},
        )
    ).status_code == 403

    # Restaurant accepts -> 200
    assert (
        await client.post(
            f"/api/orders/{oid}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_race_many_workers_one_order(integration_env: httpx.AsyncClient):
    client = integration_env
    actors = (
        await client.post("/api/eval/actors", json={"restaurants": 1, "customers": 1, "riders": 5})
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    riders = actors["riders"]

    for r in riders:
        await client.post(
            f"/api/riders/{r['id']}/location",
            json={"lat": rest["lat"], "lng": rest["lng"]},
            headers={"Authorization": f"Bearer {r['token']}"},
        )

    order = (
        await client.post(
            "/api/orders",
            json={"restaurant_id": rest["id"], "items": [{"name": "Taco", "qty": 1, "price": 150}]},
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "race1"},
        )
    ).json()
    oid = order["id"]
    raw, sig = _sign_webhook({"event_id": "evt-race1", "order_id": oid, "amount": 150})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Webhook-Signature": sig})
    await client.post(
        f"/api/orders/{oid}/status",
        json={"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )
    await client.post(
        f"/api/orders/{oid}/status",
        json={"status": "READY"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )

    redis = get_redis()

    async def run_worker():
        async with AsyncSessionLocal() as db:
            return await dispatch_order(db, redis, oid)

    results = await asyncio.gather(*[run_worker() for _ in range(10)])
    created = [r for r in results if r is not None]
    assert len(created) <= 1

    async with AsyncSessionLocal() as db:
        pending = (
            await db.scalars(select(Offer).where(Offer.order_id == oid, Offer.status == "PENDING"))
        ).all()
        assert len(pending) == 1


@pytest.mark.asyncio
async def test_race_many_orders_one_rider_capacity_2(integration_env: httpx.AsyncClient):
    client = integration_env
    actors = (
        await client.post(
            "/api/eval/actors",
            json={"restaurants": 1, "customers": 1, "riders": 1, "rider_capacity": 2},
        )
    ).json()
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    rider = actors["riders"][0]

    await client.post(
        f"/api/riders/{rider['id']}/location",
        json={"lat": rest["lat"], "lng": rest["lng"]},
        headers={"Authorization": f"Bearer {rider['token']}"},
    )

    order_ids = []
    for i in range(6):
        order = (
            await client.post(
                "/api/orders",
                json={"restaurant_id": rest["id"], "items": [{"name": "Item", "qty": 1, "price": 100}]},
                headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": f"cap-{i}"},
            )
        ).json()
        oid = order["id"]
        raw, sig = _sign_webhook({"event_id": f"evt-cap-{i}", "order_id": oid, "amount": 100})
        await client.post("/api/payments/webhook", content=raw, headers={"X-Webhook-Signature": sig})
        await client.post(
            f"/api/orders/{oid}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        )
        await client.post(
            f"/api/orders/{oid}/status",
            json={"status": "READY"},
            headers={"Authorization": f"Bearer {rest['token']}"},
        )
        order_ids.append(oid)

    redis = get_redis()

    async def dispatch_one(oid: int):
        async with AsyncSessionLocal() as db:
            return await dispatch_order(db, redis, oid)

    await asyncio.gather(*[dispatch_one(oid) for oid in order_ids])

    async with AsyncSessionLocal() as db:
        r_row = await db.scalar(select(Rider).where(Rider.user_id == rider["id"]))
        assert r_row is not None
        assert r_row.load <= 2
        offers = (await db.scalars(select(Offer).where(Offer.rider_id == rider["id"]))).all()
        assert len(offers) <= 2


@pytest.mark.asyncio
async def test_race_accept_vs_expiry(integration_env: httpx.AsyncClient):
    client = integration_env
    actors = (
        await client.post(
            "/api/eval/actors",
            json={
                "restaurants": 1,
                "customers": 1,
                "riders": 1,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
    ).json()
    assert actors["riders"][0]["capacity"] == 2
    rest = actors["restaurants"][0]
    cust = actors["customers"][0]
    rider = actors["riders"][0]

    await client.post(
        f"/api/riders/{rider['id']}/location",
        json={"lat": rest["lat"], "lng": rest["lng"]},
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    order = (
        await client.post(
            "/api/orders",
            json={"restaurant_id": rest["id"], "items": [{"name": "Soup", "qty": 1, "price": 120}]},
            headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": "exp-1"},
        )
    ).json()
    oid = order["id"]
    raw, sig = _sign_webhook({"event_id": "evt-exp-1", "order_id": oid, "amount": 120})
    await client.post("/api/payments/webhook", content=raw, headers={"X-Webhook-Signature": sig})
    await client.post(
        f"/api/orders/{oid}/status",
        json={"status": "ACCEPTED"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )
    await client.post(
        f"/api/orders/{oid}/status",
        json={"status": "READY"},
        headers={"Authorization": f"Bearer {rest['token']}"},
    )

    redis = get_redis()
    async with AsyncSessionLocal() as db:
        offer = await dispatch_order(db, redis, oid)
        for _ in range(10):
            if offer is not None:
                break
            await asyncio.sleep(0.05)
            offer = await db.scalar(
                select(Offer).where(Offer.order_id == oid, Offer.status == "PENDING")
            )
        assert offer is not None
        # Force offer to be at the moment of expiry
        await db.execute(
            text("UPDATE offers SET expires_at = clock_timestamp() - interval '1 millisecond' WHERE id = :id"),
            {"id": offer.id},
        )
        await db.commit()

    offers_list_resp = await client.get(
        f"/api/riders/{rider['id']}/offers",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert offers_list_resp.status_code == 200
    assert "offers" in offers_list_resp.json()

    async def do_sweep():
        async with AsyncSessionLocal() as db:
            return await sweep_once(db, redis)

    accept_resp, _ = await asyncio.gather(
        client.post(
            f"/api/riders/{rider['id']}/offers/{offer.id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        ),
        do_sweep(),
    )

    async with AsyncSessionLocal() as db:
        final_offer = await db.scalar(select(Offer).where(Offer.id == offer.id))
        final_order = await db.scalar(select(Order).where(Order.id == oid))
        assert final_offer is not None and final_order is not None
        # Either accepted or expired, never both
        if accept_resp.status_code == 200:
            assert final_offer.status == "ACCEPTED"
            assert final_order.rider_id == rider["id"]
        else:
            assert accept_resp.status_code == 409
            assert final_offer.status == "EXPIRED"
            assert final_order.rider_id is None

    # Verify offline sweep removes stale riders
    await redis.zadd(RIDERS_SEEN_KEY, {str(rider["id"]): time.time() - 120})
    async with AsyncSessionLocal() as db:
        sweep_res = await sweep_once(db, redis)
    assert sweep_res["offline_removed"] >= 1
    assert await redis.zscore(RIDERS_GEO_KEY, str(rider["id"])) is None
