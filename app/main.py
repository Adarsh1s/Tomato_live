from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import select

from app.auth.router import router as auth_router
from app.auth.security import hash_password
from app.config import settings
from app.db import AsyncSessionLocal
from app.errors import register_error_handlers
from app.eval.router import router as eval_router
from app.models import User
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.redis import close_redis
from app.riders.router import router as riders_router
from app.support.router import ops_router, support_router
from app.tracking.router import router as tracking_router


async def seed_admin() -> None:
    async with AsyncSessionLocal() as db:
        existing = await db.scalar(select(User).where(User.email == settings.admin_email))
        if existing is None:
            db.add(
                User(
                    email=settings.admin_email,
                    password_hash=hash_password(settings.admin_password),
                    role="admin",
                )
            )
            await db.commit()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await seed_admin()
    yield
    await close_redis()


app = FastAPI(title="Tomato Live", version="0.1.0", lifespan=lifespan)
register_error_handlers(app)

app.include_router(auth_router)
app.include_router(orders_router)
app.include_router(tracking_router)
app.include_router(riders_router)
app.include_router(payments_router)
app.include_router(support_router)
app.include_router(ops_router)
app.include_router(eval_router)


@app.get("/")
async def root() -> dict[str, str]:
    return {
        "service": "Tomato Live",
        "status": "ok",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
