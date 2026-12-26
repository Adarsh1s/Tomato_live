import time

import redis.asyncio as aioredis
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Offer, Order, OrderEvent, Restaurant, Rider
from app.redis import DISPATCH_STREAM_KEY, RIDERS_GEO_KEY, RIDERS_SEEN_KEY


async def dispatch_order(
    db: AsyncSession,
    redis: aioredis.Redis,
    order_id: int,
) -> Offer | None:
    # Fetch restaurant coordinates outside lock if possible, or inside
    order_row = await db.scalar(select(Order).where(Order.id == order_id))
    if order_row is None or order_row.status != "READY" or order_row.rider_id is not None:
        return None

    restaurant = await db.scalar(
        select(Restaurant).where(Restaurant.user_id == order_row.restaurant_id)
    )
    if restaurant is None:
        return None

    # 1. GEOSEARCH around restaurant, nearest first, up to 200
    raw_candidates = await redis.geosearch(
        RIDERS_GEO_KEY,
        longitude=restaurant.lng,
        latitude=restaurant.lat,
        radius=settings.dispatch_radius_km,
        unit="km",
        sort="ASC",
        count=200,
    )
    if raw_candidates:
        cutoff = time.time() - settings.rider_offline_seconds
        online_set = set(await redis.zrangebyscore(RIDERS_SEEN_KEY, cutoff, "+inf"))
        candidates = [int(r) for r in raw_candidates if str(r) in online_set]
    else:
        candidates = []

    # 2. Lock order with FOR UPDATE SKIP LOCKED
    order = await db.scalar(
        select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
    )
    if order is None or order.status != "READY" or order.rider_id is not None:
        await db.rollback()
        return None

    existing_pending = await db.scalar(
        select(Offer.id).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    if existing_pending is not None:
        await db.rollback()
        return None

    # 3. Walk candidates nearest first
    for rider_id in candidates:
        recent_offer = await db.scalar(
            select(Offer.id).where(
                Offer.order_id == order.id,
                Offer.rider_id == rider_id,
                Offer.created_at
                > text(f"clock_timestamp() - interval '{settings.dispatch_cooldown_seconds} seconds'"),
            )
        )
        if recent_offer is not None:
            continue

        reserved = await db.scalar(
            update(Rider)
            .where(Rider.user_id == rider_id, Rider.load < Rider.capacity)
            .values(load=Rider.load + 1)
            .returning(Rider.user_id)
        )
        if reserved is None:
            continue

        # 4. Insert offer and commit
        expires_expr = text(
            f"clock_timestamp() + interval '{settings.dispatch_offer_ttl_seconds} seconds'"
        )
        offer = Offer(
            order_id=order.id,
            rider_id=rider_id,
            status="PENDING",
            expires_at=expires_expr,
        )
        db.add(offer)
        order.next_dispatch_at = None
        db.add(OrderEvent(order_id=order.id, type="OFFER_SENT", actor=f"rider:{rider_id}"))
        await db.commit()
        await db.refresh(offer)
        return offer

    # 5. Nobody qualifies: retry in 3 seconds
    order.next_dispatch_at = text(
        f"clock_timestamp() + interval '{settings.dispatch_retry_delay_seconds} seconds'"
    )
    await db.commit()
    return None


async def sweep_once(db: AsyncSession, redis: aioredis.Redis) -> dict[str, int]:
    expired_count = 0
    requeued_count = 0
    offline_removed = 0

    # 1. Expire overdue pending offers
    overdue_rows = (
        await db.execute(
            select(Offer.id, Offer.order_id).where(
                Offer.status == "PENDING",
                Offer.expires_at <= text("clock_timestamp()"),
            )
        )
    ).all()

    for offer_id, order_id in overdue_rows:
        order = await db.scalar(
            select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
        )
        if order is None:
            await db.rollback()
            continue
        offer = await db.scalar(select(Offer).where(Offer.id == offer_id).with_for_update())
        if offer is None or offer.status != "PENDING":
            await db.rollback()
            continue

        still_overdue = await db.scalar(
            select(Offer.id).where(
                Offer.id == offer_id,
                Offer.expires_at <= text("clock_timestamp()"),
            )
        )
        if still_overdue is None:
            await db.rollback()
            continue

        offer.status = "EXPIRED"
        await db.execute(
            update(Rider)
            .where(Rider.user_id == offer.rider_id, Rider.load > 0)
            .values(load=Rider.load - 1)
        )
        if order.status == "READY" and order.rider_id is None:
            order.next_dispatch_at = text("clock_timestamp()")
        db.add(OrderEvent(order_id=order.id, type="OFFER_EXPIRED", actor="sweeper"))
        await db.commit()
        expired_count += 1

    # 2. Re-enqueue READY, unassigned orders that are due and have no pending offer
    pending_subq = select(Offer.order_id).where(Offer.status == "PENDING")
    due_orders = (
        await db.scalars(
            select(Order.id).where(
                Order.status == "READY",
                Order.rider_id.is_(None),
                ~Order.id.in_(pending_subq),
                (Order.next_dispatch_at.is_(None))
                | (Order.next_dispatch_at <= text("clock_timestamp()")),
            )
        )
    ).all()

    for oid in due_orders:
        await redis.xadd(DISPATCH_STREAM_KEY, {"order_id": str(oid)})
        requeued_count += 1

    # 3. Remove riders not seen for 60 seconds from both keys
    cutoff = time.time() - settings.rider_offline_seconds
    stale_riders = await redis.zrangebyscore(RIDERS_SEEN_KEY, "-inf", cutoff)
    if stale_riders:
        async with redis.pipeline(transaction=False) as pipe:
            pipe.zrem(RIDERS_GEO_KEY, *stale_riders)
            pipe.zrem(RIDERS_SEEN_KEY, *stale_riders)
            await pipe.execute()
        offline_removed = len(stale_riders)

    return {
        "expired_offers": expired_count,
        "requeued_orders": requeued_count,
        "offline_removed": offline_removed,
    }
