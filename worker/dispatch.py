import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

import redis.asyncio as redis
from sqlalchemy import func, select

from app.config import settings
from app.db import AsyncSessionLocal
from app.models import Assignment, AssignmentStatus, Offer, OfferStatus, Order, OrderStatus, User, UserRole

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("dispatch_worker")

DISPATCH_QUEUE = settings.dispatch_queue_name
RIDER_GEO_KEY = settings.rider_geo_key
RIDER_ONLINE_PREFIX = "rider:online:"
OFFER_TTL_SECONDS = settings.offer_ttl_seconds
SEARCH_RADII_M = [1000, 3000, 5000, 10000, 20000]
REAPER_INTERVAL_SECONDS = 5


async def get_redis() -> redis.Redis:
    return redis.from_url(settings.redis_url, decode_responses=True)


async def enqueue_dispatch(client: redis.Redis, order_id: str, *, delay_seconds: int = 0) -> None:
    # Simple delayed retry by sleeping is handled by caller; queue is FIFO.
    await client.rpush(DISPATCH_QUEUE, json.dumps({"type": "dispatch_order", "order_id": order_id}, separators=(",", ":")))


async def rider_is_online(client: redis.Redis, rider_id: str) -> bool:
    return await client.exists(f"{RIDER_ONLINE_PREFIX}{rider_id}") == 1


async def find_candidate_riders(client: redis.Redis, *, lat: float, lng: float) -> list[str]:
    seen: set[str] = set()
    candidates: list[str] = []
    for radius in SEARCH_RADII_M:
        try:
            results = await client.execute_command(
                "GEOSEARCH", RIDER_GEO_KEY, "FROMLONLAT", lng, lat, "BYRADIUS", radius, "m", "ASC"
            )
        except Exception:
            results = await client.georadius(RIDER_GEO_KEY, longitude=lng, latitude=lat, radius=radius, unit="m")
        for item in results or []:
            rider_id = item.decode() if isinstance(item, (bytes, bytearray)) else str(item)
            if rider_id in seen:
                continue
            seen.add(rider_id)
            if await rider_is_online(client, rider_id):
                candidates.append(rider_id)
    return candidates


async def get_active_order_count(session, rider_id: UUID) -> int:
    q = await session.execute(
        select(func.count()).select_from(Assignment).where(
            Assignment.rider_id == rider_id,
            Assignment.status == AssignmentStatus.active,
        )
    )
    return int(q.scalar_one() or 0)


async def order_has_active_assignment(session, order_id: UUID) -> bool:
    q = await session.execute(
        select(Assignment.id).where(Assignment.order_id == order_id, Assignment.status == AssignmentStatus.active)
    )
    return q.scalar_one_or_none() is not None


async def create_offer_for_order(order_id: str) -> str:
    """
    Returns: 'created' | 'retry' | 'stop'
    """
    client = await get_redis()
    try:
        async with AsyncSessionLocal() as session:
            order_q = await session.execute(select(Order).where(Order.id == UUID(order_id)))
            order = order_q.scalar_one_or_none()
            if not order:
                logger.warning("Order %s not found", order_id)
                return "stop"
            if order.status != OrderStatus.READY:
                logger.info("Order %s not READY (status=%s), stopping dispatch", order_id, order.status)
                return "stop"
            if await order_has_active_assignment(session, order.id):
                logger.info("Order %s already assigned, stopping dispatch", order_id)
                return "stop"

            now = datetime.now(timezone.utc)
            existing_pending_q = await session.execute(
                select(Offer.id).where(
                    Offer.order_id == order.id,
                    Offer.status == OfferStatus.PENDING,
                    Offer.expires_at > now,
                )
            )
            if existing_pending_q.scalar_one_or_none() is not None:
                logger.info("Order %s already has pending offer", order_id)
                return "stop"

            candidates: list[str] = []
            if order.pickup_lat is not None and order.pickup_lng is not None:
                candidates = await find_candidate_riders(client, lat=order.pickup_lat, lng=order.pickup_lng)
            else:
                try:
                    members = await client.zrange(RIDER_GEO_KEY, 0, -1)
                except Exception:
                    members = []
                for m in members:
                    rid = m.decode() if isinstance(m, (bytes, bytearray)) else str(m)
                    if await rider_is_online(client, rid):
                        candidates.append(rid)

            if not candidates:
                logger.info("No online riders found for order %s", order_id)
                return "retry"

            for rid_str in candidates:
                try:
                    rider_uuid = UUID(rid_str)
                except Exception:
                    continue

                rider_q = await session.execute(
                    select(User).where(User.id == rider_uuid, User.role == UserRole.rider, User.is_active.is_(True))
                )
                rider = rider_q.scalar_one_or_none()
                if not rider:
                    continue

                active_count = await get_active_order_count(session, rider_uuid)
                if active_count >= rider.capacity:
                    continue

                # Skip if an offer already exists for this rider/order (unique constraint)
                existing_pair_q = await session.execute(
                    select(Offer.id).where(Offer.order_id == order.id, Offer.rider_id == rider_uuid)
                )
                existing_pair = existing_pair_q.scalar_one_or_none()
                if existing_pair is not None:
                    # If it was previously expired/rejected, we could create a new one in a fuller system.
                    # Schema has unique(order_id,rider_id), so skip.
                    continue

                offer = Offer(
                    order_id=order.id,
                    rider_id=rider_uuid,
                    status=OfferStatus.PENDING,
                    expires_at=now + timedelta(seconds=OFFER_TTL_SECONDS),
                )
                session.add(offer)
                try:
                    await session.commit()
                except Exception:
                    await session.rollback()
                    logger.info("Offer insert conflict for order=%s rider=%s", order_id, rid_str)
                    continue
                logger.info("Created offer %s for order %s -> rider %s", offer.id, order.id, rider.id)
                return "created"

            logger.info("No eligible rider with capacity/new-offer slot for order %s", order_id)
            return "retry"
    finally:
        await client.aclose()


async def reap_expired_offers() -> None:
    client = await get_redis()
    try:
        async with AsyncSessionLocal() as session:
            now = datetime.now(timezone.utc)
            expired_q = await session.execute(
                select(Offer).where(Offer.status == OfferStatus.PENDING, Offer.expires_at <= now)
            )
            expired_offers = expired_q.scalars().all()
            if not expired_offers:
                return
            affected_order_ids: set[str] = set()
            for offer in expired_offers:
                offer.status = OfferStatus.EXPIRED
                affected_order_ids.add(str(offer.order_id))
            await session.commit()

        async with AsyncSessionLocal() as session:
            for oid in affected_order_ids:
                order_q = await session.execute(select(Order).where(Order.id == UUID(oid)))
                order = order_q.scalar_one_or_none()
                if not order or order.status != OrderStatus.READY:
                    continue
                if await order_has_active_assignment(session, order.id):
                    continue
                now2 = datetime.now(timezone.utc)
                pending_q = await session.execute(
                    select(Offer.id).where(Offer.order_id == order.id, Offer.status == OfferStatus.PENDING, Offer.expires_at > now2)
                )
                if pending_q.scalar_one_or_none() is not None:
                    continue
                await enqueue_dispatch(client, oid)
                logger.info("Re-queued order %s after offer expiry", oid)
    finally:
        await client.aclose()


async def dispatch_loop() -> None:
    client = await get_redis()
    logger.info("Dispatch worker started. queue=%s", DISPATCH_QUEUE)
    try:
        while True:
            item = await client.blpop(DISPATCH_QUEUE, timeout=5)
            if not item:
                continue
            _, raw = item
            try:
                payload = json.loads(raw)
            except Exception:
                logger.warning("Invalid job payload: %r", raw)
                continue
            if payload.get("type") != "dispatch_order":
                logger.warning("Unknown job type: %s", payload.get("type"))
                continue
            order_id = payload.get("order_id")
            if not order_id:
                continue
            try:
                result = await create_offer_for_order(str(order_id))
                if result == "retry":
                    await asyncio.sleep(2)
                    await enqueue_dispatch(client, str(order_id))
            except Exception:
                logger.exception("Failed processing dispatch job for order %s", order_id)
                await asyncio.sleep(1)
    finally:
        await client.aclose()


async def reaper_loop() -> None:
    logger.info("Offer reaper started (interval=%ss)", REAPER_INTERVAL_SECONDS)
    while True:
        try:
            await reap_expired_offers()
        except Exception:
            logger.exception("Reaper iteration failed")
        await asyncio.sleep(REAPER_INTERVAL_SECONDS)


async def main() -> None:
    await asyncio.gather(dispatch_loop(), reaper_loop())


if __name__ == "__main__":
    asyncio.run(main())
