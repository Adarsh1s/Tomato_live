from typing import Literal

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import create_access_token, hash_password, verify_password
from app.db import get_db
from app.errors import AppError
from app.models import Restaurant, Rider, User
from app.rate_limit import rate_limit

router = APIRouter(prefix="/api/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=4, max_length=128)
    role: Literal["customer", "restaurant", "rider"]
    name: str | None = None
    lat: float | None = None
    lng: float | None = None
    capacity: int = Field(default=2, ge=1, le=20)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: int
    email: str
    role: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    existing = await db.scalar(select(User).where(User.email == body.email))
    if existing is not None:
        raise AppError(
            code="EMAIL_EXISTS",
            message="Email already registered",
            status_code=status.HTTP_409_CONFLICT,
        )

    user = User(
        email=body.email,
        password_hash=hash_password(body.password),
        role=body.role,
        lat=body.lat,
        lng=body.lng,
    )
    db.add(user)
    await db.flush()

    if body.role == "restaurant":
        db.add(
            Restaurant(
                user_id=user.id,
                name=body.name or f"Restaurant {user.id}",
                lat=body.lat if body.lat is not None else 0.0,
                lng=body.lng if body.lng is not None else 0.0,
            )
        )
    elif body.role == "rider":
        db.add(Rider(user_id=user.id, capacity=body.capacity, load=0))

    await db.commit()
    token = create_access_token(user.id, user.role)
    return TokenResponse(
        access_token=token,
        user=UserOut(id=user.id, email=user.email, role=user.role),
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit("login", limit=30, window_seconds=60))],
)
async def login(body: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    user = await db.scalar(select(User).where(User.email == body.email))
    if user is None or not verify_password(body.password, user.password_hash):
        raise AppError(
            code="INVALID_CREDENTIALS",
            message="Invalid email or password",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    token = create_access_token(user.id, user.role)
    return TokenResponse(
        access_token=token,
        user=UserOut(id=user.id, email=user.email, role=user.role),
    )
