import json
import time
from datetime import datetime

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_roles
from app.db import get_db
from app.errors import AppError
from app.models import Offer, Order, OrderEvent, User
from app.redis import (
    RIDERS_GEO_KEY,
    RIDERS_SEEN_KEY,
    get_redis,
    order_channel_key,
    rider_orders_key,
)

router = APIRouter(prefix="/api/riders", tags=["riders"])


class LocationPingRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class OfferOut(BaseModel):
    offer_id: int
    id: int
    order_id: int
    rider_id: int
    status: str
    expires_at: datetime


class RiderOffersResponse(BaseModel):
    offers: list[OfferOut]


@router.post("/{rider_id}/location")
async def update_location(
    rider_id: int,
    body: LocationPingRequest,
    user: User = Depends(require_roles("rider")),
) -> dict[str, object]:
    if user.id != rider_id:
        raise AppError(
            code="FORBIDDEN",
            message="Riders can only update their own location",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    redis = get_redis()
    now = time.time()
    active_orders = await redis.smembers(rider_orders_key(rider_id))

    async with redis.pipeline(transaction=False) as pipe:
        pipe.geoadd(RIDERS_GEO_KEY, [body.lng, body.lat, str(rider_id)])
        pipe.zadd(RIDERS_SEEN_KEY, {str(rider_id): now})
        for oid in active_orders:
            pipe.publish(
                order_channel_key(int(oid)),
                json.dumps(
                    {
                        "event": "location",
                        "order_id": int(oid),
                        "rider_id": rider_id,
                        "lat": body.lat,
                        "lng": body.lng,
                        "ts": now,
                    }
                ),
            )
        await pipe.execute()

    return {"ok": True, "rider_id": rider_id, "lat": body.lat, "lng": body.lng}


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def list_offers(
    rider_id: int,
    user: User = Depends(require_roles("rider")),
    db: AsyncSession = Depends(get_db),
) -> RiderOffersResponse:
    if user.id != rider_id:
        raise AppError(
            code="FORBIDDEN",
            message="Riders can only view their own offers",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    rows = (
        await db.scalars(
            select(Offer)
            .where(
                Offer.rider_id == rider_id,
                Offer.status == "PENDING",
                Offer.expires_at > text("clock_timestamp()"),
            )
            .order_by(Offer.id.desc())
        )
    ).all()

    return RiderOffersResponse(
        offers=[
            OfferOut(
                offer_id=o.id,
                id=o.id,
                order_id=o.order_id,
                rider_id=o.rider_id,
                status=o.status,
                expires_at=o.expires_at,
            )
            for o in rows
        ]
    )


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=OfferOut)
async def accept_offer(
    rider_id: int,
    offer_id: int,
    user: User = Depends(require_roles("rider")),
    db: AsyncSession = Depends(get_db),
) -> OfferOut:
    if user.id != rider_id:
        raise AppError(
            code="FORBIDDEN",
            message="Riders can only accept their own offers",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    order_id = await db.scalar(select(Offer.order_id).where(Offer.id == offer_id))
    if order_id is None:
        raise AppError(
            code="OFFER_NOT_FOUND",
            message="Offer not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    # Lock order first, then offer, to match dispatch lock ordering
    order = await db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    offer = await db.scalar(select(Offer).where(Offer.id == offer_id).with_for_update())

    if order is None or offer is None:
        raise AppError(
            code="OFFER_NOT_FOUND",
            message="Offer or order not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if offer.rider_id != rider_id:
        raise AppError(
            code="FORBIDDEN",
            message="Offer belongs to a different rider",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    # Idempotent retry by the winning rider
    if offer.status == "ACCEPTED" and order.rider_id == rider_id:
        await db.commit()
        return OfferOut(
            offer_id=offer.id,
            id=offer.id,
            order_id=offer.order_id,
            rider_id=offer.rider_id,
            status=offer.status,
            expires_at=offer.expires_at,
        )

    is_unexpired = await db.scalar(
        select(Offer.id).where(Offer.id == offer_id, Offer.expires_at > text("clock_timestamp()"))
    )

    if (
        offer.status != "PENDING"
        or is_unexpired is None
        or order.status != "READY"
        or order.rider_id is not None
    ):
        await db.rollback()
        raise AppError(
            code="OFFER_CONFLICT",
            message="Offer is expired, cancelled, or order is already taken",
            status_code=status.HTTP_409_CONFLICT,
        )

    offer.status = "ACCEPTED"
    order.rider_id = rider_id
    order.next_dispatch_at = None
    db.add(OrderEvent(order_id=order.id, type="OFFER_ACCEPTED", actor=f"rider:{rider_id}"))
    await db.commit()

    redis = get_redis()
    await redis.sadd(rider_orders_key(rider_id), str(order.id))
    await redis.publish(
        order_channel_key(order.id),
        json.dumps(
            {
                "event": "status",
                "order_id": order.id,
                "status": order.status,
                "rider_id": order.rider_id,
            }
        ),
    )

    return OfferOut(
        offer_id=offer.id,
        id=offer.id,
        order_id=offer.order_id,
        rider_id=offer.rider_id,
        status=offer.status,
        expires_at=offer.expires_at,
    )
