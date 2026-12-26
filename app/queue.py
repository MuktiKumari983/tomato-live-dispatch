import json
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as redis

from app.config import settings


def get_redis() -> redis.Redis:
    return redis.from_url(settings.redis_url, decode_responses=True)


async def enqueue_dispatch_job(order_id: str) -> None:
    client = get_redis()
    try:
        payload: dict[str, Any] = {"type": "dispatch_order", "order_id": order_id}
        await client.rpush(settings.dispatch_queue_name, json.dumps(payload, separators=(",", ":")))
    finally:
        await client.aclose()


def tracking_channel(order_id: str) -> str:
    return f"order:track:{order_id}"


async def publish_tracking_event(order_id: str, event: dict[str, Any]) -> None:
    client = get_redis()
    try:
        payload = {"ts": datetime.now(timezone.utc).isoformat(), **event}
        await client.publish(tracking_channel(order_id), json.dumps(payload, separators=(",", ":"), default=str))
    finally:
        await client.aclose()
