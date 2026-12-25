from fastapi import Request, status
from app.config import settings
from app.errors import AppError
from app.redis import get_redis


def rate_limit(scope: str, limit: int, window_seconds: int = 60):
    async def _limiter(request: Request) -> None:
        if not settings.rate_limit_enabled:
            return
        client_ip = request.client.host if request.client else "unknown"
        key = f"rl:{scope}:{client_ip}"
        redis = get_redis()
        try:
            current = await redis.incr(key)
            if current == 1:
                await redis.expire(key, window_seconds)
            if current > limit:
                raise AppError(
                    code="RATE_LIMITED",
                    message="Too many requests, please try again later",
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    details={"scope": scope, "limit": limit, "window_seconds": window_seconds},
                )
        except AppError:
            raise
        except Exception:
            # Fail open if Redis is temporarily unavailable
            return

    return _limiter
