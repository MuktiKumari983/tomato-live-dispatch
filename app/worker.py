import asyncio
import json
import logging

import redis.asyncio as redis

from app.config import settings

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("worker")


async def process_job(payload: dict) -> None:
    # Placeholder: dispatch logic (find riders, create offers) would be implemented here.
    logger.info("Dispatch job received: %s", payload)


async def main() -> None:
    client = redis.from_url(settings.redis_url, decode_responses=True)
    logger.info("Worker started. Redis=%s queue=%s", settings.redis_url, settings.dispatch_queue_name)
    try:
        while True:
            item = await client.blpop(settings.dispatch_queue_name, timeout=5)
            if not item:
                continue
            _, raw = item
            try:
                payload = json.loads(raw)
            except Exception:
                logger.warning("Invalid job payload: %r", raw)
                continue
            try:
                await process_job(payload)
            except Exception:
                logger.exception("Job processing failed")
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
