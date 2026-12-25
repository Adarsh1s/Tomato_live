import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import get_current_user, require_roles
from app.config import settings
from app.db import get_db
from app.errors import AppError
from app.models import IdempotencyKey, Offer, Order, OrderEvent, Restaurant, Rider, User
from app.redis import (
    DISPATCH_STREAM_KEY,
    RIDERS_GEO_KEY,
    get_redis,
    order_channel_key,
    rider_orders_key,
)
from app.tracking.eta import compute_eta_minutes, travel_minutes

router = APIRouter(prefix="/api/orders", tags=["orders"])


class OrderItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    qty: int = Field(ge=1, le=100)
    price: int = Field(ge=0)


class DropLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class CreateOrderRequest(BaseModel):
    restaurant_id: int
    items: list[OrderItemIn] = Field(min_length=1)
    drop: DropLocationIn | None = None


class UpdateStatusRequest(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class OrderOut(BaseModel):
    id: int
    status: str
    total: int
    payment_status: str
    rider_id: int | None
    eta: int | None


def _hash_request(body: CreateOrderRequest) -> str:
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_order_access(order: Order, user: User) -> None:
    if user.role == "admin":
        return
    if user.role == "customer" and order.customer_id == user.id:
        return
    if user.role == "restaurant" and order.restaurant_id == user.id:
        return
    if user.role == "rider" and order.rider_id == user.id:
        return
    raise AppError(
        code="FORBIDDEN",
        message="You do not have access to this order",
        status_code=status.HTTP_403_FORBIDDEN,
    )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_order(
    body: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(require_roles("customer")),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    if not idempotency_key:
        raise AppError(
            code="MISSING_IDEMPOTENCY_KEY",
            message="Idempotency-Key header is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    req_hash = _hash_request(body)

    stmt = (
        pg_insert(IdempotencyKey)
        .values(customer_id=user.id, key=idempotency_key, request_hash=req_hash)
        .on_conflict_do_nothing(index_elements=["customer_id", "key"])
        .returning(IdempotencyKey.id)
    )
    inserted_id = await db.scalar(stmt)

    if inserted_id is None:
        existing = await db.scalar(
            select(IdempotencyKey)
            .where(IdempotencyKey.customer_id == user.id, IdempotencyKey.key == idempotency_key)
            .with_for_update()
        )
        if existing is None:
            raise AppError(
                code="IDEMPOTENCY_CONFLICT",
                message="Idempotency state unavailable",
                status_code=status.HTTP_409_CONFLICT,
            )
        if existing.request_hash != req_hash:
            raise AppError(
                code="IDEMPOTENCY_MISMATCH",
                message="Idempotency-Key reused with different request payload",
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        await db.commit()
        return JSONResponse(status_code=status.HTTP_201_CREATED, content=existing.response)

    restaurant = await db.scalar(select(Restaurant).where(Restaurant.user_id == body.restaurant_id))
    if restaurant is None:
        await db.rollback()
        raise AppError(
            code="RESTAURANT_NOT_FOUND",
            message="Restaurant not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if body.drop is not None:
        drop_lat, drop_lng = body.drop.lat, body.drop.lng
    elif user.lat is not None and user.lng is not None:
        drop_lat, drop_lng = user.lat, user.lng
    else:
        await db.rollback()
        raise AppError(
            code="MISSING_DROP_LOCATION",
            message="Drop location is required when customer has no default location",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    total = sum(item.qty * item.price for item in body.items)
    order = Order(
        customer_id=user.id,
        restaurant_id=restaurant.user_id,
        items=[item.model_dump() for item in body.items],
        total=total,
        status="PLACED",
        payment_status="UNPAID",
        drop_lat=drop_lat,
        drop_lng=drop_lng,
    )
    db.add(order)
    await db.flush()

    db.add(OrderEvent(order_id=order.id, type="ORDER_PLACED", actor=f"customer:{user.id}"))

    eta = compute_eta_minutes(
        status=order.status,
        accepted_at=None,
        rest_lat=restaurant.lat,
        rest_lng=restaurant.lng,
        drop_lat=drop_lat,
        drop_lng=drop_lng,
    )
    response_payload: dict[str, Any] = {
        "id": order.id,
        "status": order.status,
        "total": order.total,
        "payment_status": order.payment_status,
        "rider_id": order.rider_id,
        "eta": eta,
    }

    await db.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.id == inserted_id)
        .values(response=response_payload)
    )
    await db.commit()
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=response_payload)


@router.post("/{order_id}/status", response_model=OrderOut)
async def update_order_status(
    order_id: int,
    body: UpdateStatusRequest,
    user: User = Depends(require_roles("restaurant", "rider", "customer", "admin")),
    db: AsyncSession = Depends(get_db),
) -> OrderOut:
    order = await db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if order is None:
        raise AppError(
            code="ORDER_NOT_FOUND",
            message="Order not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    restaurant = await db.scalar(select(Restaurant).where(Restaurant.user_id == order.restaurant_id))
    if restaurant is None:
        raise AppError(
            code="RESTAURANT_NOT_FOUND",
            message="Restaurant not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    target = body.status
    current = order.status
    now = datetime.now(UTC)

    enqueue_dispatch = False
    remove_from_rider_id: int | None = None

    if target == "ACCEPTED":
        if user.role != "restaurant" or order.restaurant_id != user.id:
            raise AppError(code="FORBIDDEN", message="Only the order's restaurant can accept", status_code=403)
        if current != "PLACED":
            raise AppError(code="INVALID_TRANSITION", message=f"Cannot transition from {current} to ACCEPTED", status_code=409)
        if order.payment_status != "PAID":
            raise AppError(code="PAYMENT_REQUIRED", message="Order must be PAID before accepting", status_code=409)
        order.status = "ACCEPTED"
        order.accepted_at = now
        est_minutes = settings.prep_time_minutes + travel_minutes(
            restaurant.lat, restaurant.lng, order.drop_lat, order.drop_lng
        )
        order.promised_at = now + timedelta(minutes=est_minutes)

    elif target == "READY":
        if user.role != "restaurant" or order.restaurant_id != user.id:
            raise AppError(code="FORBIDDEN", message="Only the order's restaurant can mark READY", status_code=403)
        if current != "ACCEPTED":
            raise AppError(code="INVALID_TRANSITION", message=f"Cannot transition from {current} to READY", status_code=409)
        order.status = "READY"
        order.next_dispatch_at = now
        enqueue_dispatch = True

    elif target == "PICKED_UP":
        if user.role != "rider" or order.rider_id != user.id:
            raise AppError(code="FORBIDDEN", message="Only the assigned rider can mark PICKED_UP", status_code=403)
        if current != "READY":
            raise AppError(code="INVALID_TRANSITION", message=f"Cannot transition from {current} to PICKED_UP", status_code=409)
        order.status = "PICKED_UP"

    elif target == "DELIVERED":
        if user.role != "rider" or order.rider_id != user.id:
            raise AppError(code="FORBIDDEN", message="Only the assigned rider can mark DELIVERED", status_code=403)
        if current != "PICKED_UP":
            raise AppError(code="INVALID_TRANSITION", message=f"Cannot transition from {current} to DELIVERED", status_code=409)
        order.status = "DELIVERED"
        if order.rider_id is not None:
            await db.execute(
                update(Rider)
                .where(Rider.user_id == order.rider_id, Rider.load > 0)
                .values(load=Rider.load - 1)
            )
            remove_from_rider_id = order.rider_id

    elif target == "CANCELLED":
        if current == "PLACED":
            allowed = (
                user.role == "admin"
                or (user.role == "customer" and order.customer_id == user.id)
                or (user.role == "restaurant" and order.restaurant_id == user.id)
            )
            if not allowed:
                raise AppError(code="FORBIDDEN", message="Not allowed to cancel this order", status_code=403)
        elif current == "ACCEPTED":
            allowed = user.role == "admin" or (user.role == "restaurant" and order.restaurant_id == user.id)
            if not allowed:
                raise AppError(code="FORBIDDEN", message="Only restaurant or admin can cancel an ACCEPTED order", status_code=403)
        elif current == "READY":
            if user.role != "admin":
                raise AppError(code="FORBIDDEN", message="Only admin can cancel a READY order", status_code=403)
            pending_offer = await db.scalar(
                select(Offer)
                .where(Offer.order_id == order.id, Offer.status == "PENDING")
                .with_for_update()
            )
            if pending_offer is not None:
                pending_offer.status = "CANCELLED"
                await db.execute(
                    update(Rider)
                    .where(Rider.user_id == pending_offer.rider_id, Rider.load > 0)
                    .values(load=Rider.load - 1)
                )
            elif order.rider_id is not None:
                await db.execute(
                    update(Rider)
                    .where(Rider.user_id == order.rider_id, Rider.load > 0)
                    .values(load=Rider.load - 1)
                )
                remove_from_rider_id = order.rider_id
        else:
            raise AppError(
                code="INVALID_TRANSITION",
                message=f"Cannot cancel order in status {current}",
                status_code=409,
            )
        order.status = "CANCELLED"

    db.add(OrderEvent(order_id=order.id, type=f"STATUS_{target}", actor=f"{user.role}:{user.id}"))
    await db.commit()

    redis = get_redis()
    if enqueue_dispatch:
        await redis.xadd(DISPATCH_STREAM_KEY, {"order_id": str(order.id)})
    if remove_from_rider_id is not None:
        await redis.srem(rider_orders_key(remove_from_rider_id), str(order.id))

    rider_pos = None
    if order.rider_id is not None:
        pos = await redis.geopos(RIDERS_GEO_KEY, str(order.rider_id))
        if pos and pos[0] is not None:
            rider_pos = (float(pos[0][1]), float(pos[0][0]))

    eta = compute_eta_minutes(
        status=order.status,
        accepted_at=order.accepted_at,
        rest_lat=restaurant.lat,
        rest_lng=restaurant.lng,
        drop_lat=order.drop_lat,
        drop_lng=order.drop_lng,
        rider_pos=rider_pos,
    )

    await redis.publish(
        order_channel_key(order.id),
        json.dumps(
            {
                "event": "status",
                "order_id": order.id,
                "status": order.status,
                "rider_id": order.rider_id,
                "eta": eta,
            }
        ),
    )

    return OrderOut(
        id=order.id,
        status=order.status,
        total=order.total,
        payment_status=order.payment_status,
        rider_id=order.rider_id,
        eta=eta,
    )


@router.get("/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrderOut:
    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        raise AppError(
            code="ORDER_NOT_FOUND",
            message="Order not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    _check_order_access(order, user)

    restaurant = await db.scalar(select(Restaurant).where(Restaurant.user_id == order.restaurant_id))
    rider_pos = None
    if order.rider_id is not None:
        redis = get_redis()
        pos = await redis.geopos(RIDERS_GEO_KEY, str(order.rider_id))
        if pos and pos[0] is not None:
            rider_pos = (float(pos[0][1]), float(pos[0][0]))

    eta = None
    if restaurant is not None:
        eta = compute_eta_minutes(
            status=order.status,
            accepted_at=order.accepted_at,
            rest_lat=restaurant.lat,
            rest_lng=restaurant.lng,
            drop_lat=order.drop_lat,
            drop_lng=order.drop_lng,
            rider_pos=rider_pos,
        )

    return OrderOut(
        id=order.id,
        status=order.status,
        total=order.total,
        payment_status=order.payment_status,
        rider_id=order.rider_id,
        eta=eta,
    )
