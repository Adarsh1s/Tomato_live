import asyncio
import logging
import socket

from redis.exceptions import ResponseError

from app.db import AsyncSessionLocal
from app.dispatch.service import dispatch_order, sweep_once
from app.redis import DISPATCH_GROUP_NAME, DISPATCH_STREAM_KEY, close_redis, get_redis

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("tomato.worker")


async def ensure_consumer_group() -> None:
    redis = get_redis()
    try:
        await redis.xgroup_create(
            name=DISPATCH_STREAM_KEY,
            groupname=DISPATCH_GROUP_NAME,
            id="0",
            mkstream=True,
        )
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def process_message(msg_id: str, fields: dict[str, str]) -> None:
    redis = get_redis()
    order_id = int(fields["order_id"])
    try:
        async with AsyncSessionLocal() as db:
            await dispatch_order(db, redis, order_id)
    except Exception:
        logger.exception("Error dispatching order %s", order_id)
    finally:
        await redis.xack(DISPATCH_STREAM_KEY, DISPATCH_GROUP_NAME, msg_id)


async def stream_consumer_loop(stop_event: asyncio.Event) -> None:
    redis = get_redis()
    consumer_name = f"worker-{socket.gethostname()}"
    await ensure_consumer_group()
    logger.info("Stream consumer started as %s", consumer_name)

    while not stop_event.is_set():
        try:
            entries = await redis.xreadgroup(
                groupname=DISPATCH_GROUP_NAME,
                consumername=consumer_name,
                streams={DISPATCH_STREAM_KEY: ">"},
                count=20,
                block=1000,
            )
            if not entries:
                continue
            tasks = []
            for _stream, messages in entries:
                for msg_id, fields in messages:
                    tasks.append(asyncio.create_task(process_message(msg_id, fields)))
            if tasks:
                await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            break
        except ResponseError as exc:
            if "NOGROUP" in str(exc):
                logger.warning("Stream/group missing, recreating consumer group")
                await ensure_consumer_group()
            else:
                logger.exception("Stream consumer Redis error")
                await asyncio.sleep(1.0)
        except Exception:
            logger.exception("Stream consumer loop error")
            await asyncio.sleep(1.0)


async def sweeper_loop(stop_event: asyncio.Event) -> None:
    redis = get_redis()
    logger.info("Sweeper loop started")
    while not stop_event.is_set():
        try:
            async with AsyncSessionLocal() as db:
                await sweep_once(db, redis)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Sweeper loop error")
        await asyncio.sleep(1.0)


async def main() -> None:
    stop_event = asyncio.Event()
    try:
        await asyncio.gather(
            stream_consumer_loop(stop_event),
            sweeper_loop(stop_event),
        )
    finally:
        await close_redis()


if __name__ == "__main__":
    asyncio.run(main())
