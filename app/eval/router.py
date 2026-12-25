import random
import uuid

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import create_access_token, hash_password
from app.config import settings
from app.db import get_db
from app.errors import AppError
from app.models import Restaurant, Rider, User

router = APIRouter(prefix="/api/eval", tags=["eval"])

LONG_LIVED_MINUTES = 60 * 24 * 7  # 7 days


class NearPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    near: NearPoint | None = None
    center_lat: float = 12.9716
    center_lng: float = 77.5946
    restaurants: int = Field(default=3, ge=0, le=100)
    customers: int = Field(default=5, ge=0, le=500)
    riders: int = Field(default=5, ge=0, le=500)
    rider_capacity: int = Field(default=2, ge=1, le=20)
    spread_deg: float = Field(default=0.02, ge=0.0, le=1.0)


class ActorOut(BaseModel):
    id: int
    email: str
    role: str
    token: str
    lat: float | None = None
    lng: float | None = None
    capacity: int | None = None


class EvalActorsResponse(BaseModel):
    restaurants: list[ActorOut]
    customers: list[ActorOut]
    riders: list[ActorOut]


@router.post("/actors", response_model=EvalActorsResponse, status_code=status.HTTP_201_CREATED)
async def create_eval_actors(
    body: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),
) -> EvalActorsResponse:
    if not settings.enable_eval:
        raise AppError(
            code="NOT_FOUND",
            message="Eval endpoint is disabled",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    batch = uuid.uuid4().hex[:8]
    pw_hash = hash_password("evalpass123")

    base_lat = body.near.lat if body.near is not None else body.center_lat
    base_lng = body.near.lng if body.near is not None else body.center_lng

    def jitter(center: float) -> float:
        return center + random.uniform(-body.spread_deg, body.spread_deg)

    restaurants_out: list[ActorOut] = []
    for i in range(body.restaurants):
        lat, lng = jitter(base_lat), jitter(base_lng)
        email = f"eval_rest_{batch}_{i}@tomato.live"
        user = User(email=email, password_hash=pw_hash, role="restaurant", lat=lat, lng=lng)
        db.add(user)
        await db.flush()
        db.add(Restaurant(user_id=user.id, name=f"Eval Restaurant {i}", lat=lat, lng=lng))
        token = create_access_token(user.id, "restaurant", expires_minutes=LONG_LIVED_MINUTES)
        restaurants_out.append(
            ActorOut(id=user.id, email=email, role="restaurant", token=token, lat=lat, lng=lng)
        )

    customers_out: list[ActorOut] = []
    for i in range(body.customers):
        lat, lng = jitter(base_lat), jitter(base_lng)
        email = f"eval_cust_{batch}_{i}@tomato.live"
        user = User(email=email, password_hash=pw_hash, role="customer", lat=lat, lng=lng)
        db.add(user)
        await db.flush()
        token = create_access_token(user.id, "customer", expires_minutes=LONG_LIVED_MINUTES)
        customers_out.append(
            ActorOut(id=user.id, email=email, role="customer", token=token, lat=lat, lng=lng)
        )

    riders_out: list[ActorOut] = []
    for i in range(body.riders):
        lat, lng = jitter(base_lat), jitter(base_lng)
        email = f"eval_rider_{batch}_{i}@tomato.live"
        user = User(email=email, password_hash=pw_hash, role="rider", lat=lat, lng=lng)
        db.add(user)
        await db.flush()
        db.add(Rider(user_id=user.id, capacity=body.rider_capacity, load=0))
        token = create_access_token(user.id, "rider", expires_minutes=LONG_LIVED_MINUTES)
        riders_out.append(
            ActorOut(
                id=user.id,
                email=email,
                role="rider",
                token=token,
                lat=lat,
                lng=lng,
                capacity=body.rider_capacity,
            )
        )

    await db.commit()
    return EvalActorsResponse(
        restaurants=restaurants_out,
        customers=customers_out,
        riders=riders_out,
    )
