import asyncio
import json
import time

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from app.auth.security import get_current_user
from app.db import AsyncSessionLocal
from app.errors import AppError
from app.models import Order, Restaurant, User
from app.redis import RIDERS_GEO_KEY, get_redis, order_channel_key
from app.tracking.eta import compute_eta_minutes

router = APIRouter(prefix="/api/orders", tags=["tracking"])


@router.get("/{order_id}/track")
async def track_order(
    order_id: int,
    user: User = Depends(get_current_user),
) -> EventSourceResponse:
    # Subscribe to Redis Pub/Sub first before reading snapshot
    redis = get_redis()
    pubsub = redis.pubsub()
    channel = order_channel_key(order_id)
    await pubsub.subscribe(channel)

    try:
        # Short-lived DB session: closed before streaming begins
        async with AsyncSessionLocal() as db:
            order = await db.scalar(select(Order).where(Order.id == order_id))
            if order is None:
                raise AppError(
                    code="ORDER_NOT_FOUND",
                    message="Order not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            allowed = (
                user.role == "admin"
                or (user.role == "customer" and order.customer_id == user.id)
                or (user.role == "restaurant" and order.restaurant_id == user.id)
                or (user.role == "rider" and order.rider_id == user.id)
            )
            if not allowed:
                raise AppError(
                    code="FORBIDDEN",
                    message="You do not have access to this order",
                    status_code=status.HTTP_403_FORBIDDEN,
                )

            restaurant = await db.scalar(
                select(Restaurant).where(Restaurant.user_id == order.restaurant_id)
            )
            if restaurant is None:
                raise AppError(
                    code="RESTAURANT_NOT_FOUND",
                    message="Restaurant not found",
                    status_code=status.HTTP_404_NOT_FOUND,
                )

            order_status = order.status
            rider_id = order.rider_id
            accepted_at = order.accepted_at
            rest_lat, rest_lng = restaurant.lat, restaurant.lng
            drop_lat, drop_lng = order.drop_lat, order.drop_lng
    except Exception:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()
        raise

    rider_pos: tuple[float, float] | None = None
    if rider_id is not None:
        pos = await redis.geopos(RIDERS_GEO_KEY, str(rider_id))
        if pos and pos[0] is not None:
            rider_pos = (float(pos[0][1]), float(pos[0][0]))

    initial_eta = compute_eta_minutes(
        status=order_status,
        accepted_at=accepted_at,
        rest_lat=rest_lat,
        rest_lng=rest_lng,
        drop_lat=drop_lat,
        drop_lng=drop_lng,
        rider_pos=rider_pos,
    )

    snapshot = {
        "event": "snapshot",
        "order_id": order_id,
        "status": order_status,
        "rider_id": rider_id,
        "rider_location": (
            {"lat": rider_pos[0], "lng": rider_pos[1]} if rider_pos is not None else None
        ),
        "eta": initial_eta,
    }

    async def event_generator():
        nonlocal order_status, rider_id, rider_pos
        try:
            yield {"event": "snapshot", "data": json.dumps(snapshot)}
            last_heartbeat = time.monotonic()

            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is not None and msg.get("type") == "message":
                    try:
                        data = json.loads(msg["data"])
                    except (TypeError, json.JSONDecodeError):
                        continue

                    evt_type = data.get("event", "update")
                    if evt_type == "location":
                        rider_pos = (float(data["lat"]), float(data["lng"]))
                        data["eta"] = compute_eta_minutes(
                            status=order_status,
                            accepted_at=accepted_at,
                            rest_lat=rest_lat,
                            rest_lng=rest_lng,
                            drop_lat=drop_lat,
                            drop_lng=drop_lng,
                            rider_pos=rider_pos,
                        )
                    elif evt_type == "status":
                        order_status = data.get("status", order_status)
                        rider_id = data.get("rider_id", rider_id)
                        if "eta" not in data or data["eta"] is None:
                            data["eta"] = compute_eta_minutes(
                                status=order_status,
                                accepted_at=accepted_at,
                                rest_lat=rest_lat,
                                rest_lng=rest_lng,
                                drop_lat=drop_lat,
                                drop_lng=drop_lng,
                                rider_pos=rider_pos,
                            )

                    yield {"event": evt_type, "data": json.dumps(data)}
                    last_heartbeat = time.monotonic()
                else:
                    if time.monotonic() - last_heartbeat >= 15.0:
                        yield {"event": "ping", "data": "{}"}
                        last_heartbeat = time.monotonic()
                    await asyncio.sleep(0.05)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return EventSourceResponse(
        event_generator(),
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
        },
    )
