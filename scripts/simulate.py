import argparse
import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid

import httpx


def sign_webhook(payload: dict, secret: str) -> tuple[bytes, str]:
    t = int(time.time())
    raw = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    return raw, f"t={t},v1={sig}"


async def run_simulation(base_url: str, num_riders: int, num_orders: int, webhook_secret: str) -> None:
    async with httpx.AsyncClient(base_url=base_url, timeout=60.0) as client:
        actors = (
            await client.post(
                "/api/eval/actors",
                json={
                    "restaurants": 10,
                    "customers": 20,
                    "riders": num_riders,
                    "rider_capacity": 2,
                },
            )
        ).json()
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        riders = actors["riders"]
        stop_event = asyncio.Event()

        async def rider_loop(rider: dict):
            lat, lng = rider["lat"], rider["lng"]
            headers = {"Authorization": f"Bearer {rider['token']}"}
            while not stop_event.is_set():
                await client.post(
                    f"/api/riders/{rider['id']}/location",
                    json={"lat": lat, "lng": lng},
                    headers=headers,
                )
                offers_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
                if offers_resp.status_code == 200:
                    for offer in offers_resp.json().get("offers", []):
                        offer_id = offer.get("offer_id") or offer["id"]
                        acc = await client.post(
                            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                            headers=headers,
                        )
                        if acc.status_code == 200:
                            oid = offer["order_id"]
                            await client.post(
                                f"/api/orders/{oid}/status",
                                json={"status": "PICKED_UP"},
                                headers=headers,
                            )
                            await asyncio.sleep(0.2)
                            await client.post(
                                f"/api/orders/{oid}/status",
                                json={"status": "DELIVERED"},
                                headers=headers,
                            )
                await asyncio.sleep(5.0)

        rider_tasks = [asyncio.create_task(rider_loop(r)) for r in riders]
        await asyncio.sleep(1.0)

        delivered_count = 0
        sem = asyncio.Semaphore(20)

        async def drive_order(idx: int):
            nonlocal delivered_count
            async with sem:
                rest = restaurants[idx % len(restaurants)]
                cust = customers[idx % len(customers)]
                order_resp = await client.post(
                    "/api/orders",
                    json={
                        "restaurant_id": rest["id"],
                        "items": [{"name": "Combo", "qty": 1, "price": 200}],
                    },
                    headers={
                        "Authorization": f"Bearer {cust['token']}",
                        "Idempotency-Key": f"sim-{uuid.uuid4()}",
                    },
                )
                order_resp.raise_for_status()
                oid = order_resp.json()["id"]

                raw, sig = sign_webhook(
                    {
                        "id": f"sim-evt-{uuid.uuid4()}",
                        "type": "payment.succeeded",
                        "data": {"order_id": oid, "amount": 200},
                    },
                    webhook_secret,
                )
                await client.post(
                    "/api/payments/webhook",
                    content=raw,
                    headers={"X-Signature": sig},
                )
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

                for _ in range(60):
                    st = (
                        await client.get(
                            f"/api/orders/{oid}",
                            headers={"Authorization": f"Bearer {cust['token']}"},
                        )
                    ).json()["status"]
                    if st == "DELIVERED":
                        delivered_count += 1
                        break
                    await asyncio.sleep(1.0)

        await asyncio.gather(*[drive_order(i) for i in range(num_orders)])
        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)
        print(f"Simulation complete: {delivered_count}/{num_orders} orders delivered")

        # Verify DB invariants if DATABASE_URL is reachable
        db_url = os.environ.get("DATABASE_URL")
        if db_url:
            import asyncpg

            pg_url = db_url.replace("postgresql+asyncpg://", "postgresql://")
            conn = await asyncpg.connect(pg_url)
            try:
                dup_offers = await conn.fetchval(
                    """
                    SELECT COUNT(*) FROM (
                        SELECT order_id FROM offers
                        WHERE status = 'ACCEPTED'
                        GROUP BY order_id
                        HAVING COUNT(*) > 1
                    ) t
                    """
                )
                bad_load = await conn.fetchval(
                    "SELECT COUNT(*) FROM riders WHERE load < 0 OR load > capacity"
                )
                assert dup_offers == 0, f"Found {dup_offers} orders with >1 accepted offer"
                assert bad_load == 0, f"Found {bad_load} riders with invalid load"
                print("DB invariants verified: 0 duplicate accepted offers, 0 load violations")
            finally:
                await conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--secret", default=os.environ.get("WEBHOOK_SECRET", "whsec_aiopen_r2_test"))
    args = parser.parse_args()
    asyncio.run(run_simulation(args.url, args.riders, args.orders, args.secret))
