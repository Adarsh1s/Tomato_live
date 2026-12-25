import redis.asyncio as aioredis
from app.config import settings

_redis_client: aioredis.Redis | None = None


def get_redis() -> aioredis.Redis:
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
        )
    return _redis_client


async def close_redis() -> None:
    global _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


# Redis key helpers
RIDERS_GEO_KEY = "riders:geo"
RIDERS_SEEN_KEY = "riders:seen"
DISPATCH_STREAM_KEY = "dispatch:stream"
DISPATCH_GROUP_NAME = "dispatch:workers"


def rider_orders_key(rider_id: int) -> str:
    return f"rider:{rider_id}:orders"


def order_channel_key(order_id: int) -> str:
    return f"order:{order_id}"
