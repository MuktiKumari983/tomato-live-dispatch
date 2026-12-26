import asyncio
import json
import logging
import time
from typing import Annotated, Any, AsyncGenerator, Optional
from uuid import UUID

import hmac
import hashlib
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import AsyncSessionLocal, get_db
from app.deps import get_current_user, require_roles
from app.models import Assignment, AssignmentStatus, Order, OrderStatus, PaymentEvent, PaymentStatus, User, UserRole
from app.queue import enqueue_dispatch_job, get_redis, publish_tracking_event, tracking_channel
from app.schemas import OrderCreate, OrderOut, OrderStatusUpdate, PaymentWebhookResponse
from app.tracking import compute_eta_minutes, tracking_snapshot

router = APIRouter(prefix="/api", tags=["orders"])
logger = logging.getLogger(__name__)


def _can_transition(current: OrderStatus, target: OrderStatus, *, is_paid: bool) -> bool:
    if current == target:
        return True
    allowed: dict[OrderStatus, set[OrderStatus]] = {
        OrderStatus.PLACED: {OrderStatus.ACCEPTED, OrderStatus.CANCELLED},
        OrderStatus.ACCEPTED: {OrderStatus.READY, OrderStatus.CANCELLED},
        OrderStatus.READY: {OrderStatus.PICKED_UP},
        OrderStatus.PICKED_UP: {OrderStatus.DELIVERED},
        OrderStatus.DELIVERED: set(),
        OrderStatus.CANCELLED: set(),
    }
    if target not in allowed.get(current, set()):
        return False
    if target == OrderStatus.ACCEPTED and not is_paid:
        return False
    return True


def _ensure_order_access(order: Order, user: User, *, assigned_rider_id: UUID | None = None) -> None:
    if user.role == UserRole.admin:
        return
    if user.role == UserRole.customer and order.customer_id == user.id:
        return
    if user.role == UserRole.restaurant and (order.restaurant_id is None or order.restaurant_id == user.id):
        return
    if user.role == UserRole.rider and assigned_rider_id is not None and user.id == assigned_rider_id:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to access this order")


async def _get_active_assignment(db: AsyncSession, order_id: UUID) -> Assignment | None:
    q = await db.execute(
        select(Assignment).where(Assignment.order_id == order_id, Assignment.status == AssignmentStatus.active)
    )
    return q.scalar_one_or_none()


async def _get_rider_coords(order_id: str, rider_id: str | None) -> tuple[Optional[float], Optional[float]]:
    if not rider_id:
        return None, None
    client = get_redis()
    try:
        pos = await client.geopos(settings.rider_geo_key, rider_id)
        if pos and pos[0]:
            lon, lat = pos[0]
            return float(lat), float(lon)
        return None, None
    finally:
        await client.aclose()


@router.post("/orders", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreate,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(require_roles(UserRole.customer))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> OrderOut:
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Idempotency-Key header is required")
    idem = idempotency_key.strip()
    if len(idem) > 128:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Idempotency-Key is too long")

    existing_q = await db.execute(
        select(Order).where(Order.customer_id == current_user.id, Order.idempotency_key == idem)
    )
    existing = existing_q.scalar_one_or_none()
    if existing:
        response.status_code = status.HTTP_200_OK
        return OrderOut.model_validate(existing)

    order = Order(
        customer_id=current_user.id,
        restaurant_id=payload.restaurant_id,
        total=payload.total,
        status=OrderStatus.PLACED,
        payment_status=PaymentStatus.pending,
        idempotency_key=idem,
        pickup_lat=payload.pickup_lat,
        pickup_lng=payload.pickup_lng,
        dropoff_lat=payload.dropoff_lat,
        dropoff_lng=payload.dropoff_lng,
    )
    db.add(order)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_q = await db.execute(
            select(Order).where(Order.customer_id == current_user.id, Order.idempotency_key == idem)
        )
        existing = existing_q.scalar_one_or_none()
        if existing:
            response.status_code = status.HTTP_200_OK
            return OrderOut.model_validate(existing)
        raise
    await db.refresh(order)
    response.status_code = status.HTTP_201_CREATED
    return OrderOut.model_validate(order)


@router.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> OrderOut:
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    assignment = await _get_active_assignment(db, order_id)
    _ensure_order_access(order, current_user, assigned_rider_id=assignment.rider_id if assignment else None)
    return OrderOut.model_validate(order)


@router.post("/orders/{order_id}/status", response_model=OrderOut)
async def update_order_status(
    order_id: UUID,
    payload: OrderStatusUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> OrderOut:
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    assignment = await _get_active_assignment(db, order_id)
    _ensure_order_access(order, current_user, assigned_rider_id=assignment.rider_id if assignment else None)

    target = payload.status
    if target == OrderStatus.CANCELLED:
        if order.status == OrderStatus.PLACED and current_user.role not in {UserRole.customer, UserRole.admin}:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only customer/admin can cancel a placed order")
        if order.status == OrderStatus.ACCEPTED and current_user.role not in {UserRole.restaurant, UserRole.admin}:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only restaurant/admin can cancel an accepted order")
    if target == OrderStatus.ACCEPTED and current_user.role not in {UserRole.restaurant, UserRole.admin}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only restaurant/admin can accept order")
    if target == OrderStatus.READY and current_user.role not in {UserRole.restaurant, UserRole.admin}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only restaurant/admin can mark ready")
    if target == OrderStatus.PICKED_UP and current_user.role not in {UserRole.rider, UserRole.admin}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only rider/admin can mark picked up")
    if target == OrderStatus.DELIVERED and current_user.role not in {UserRole.rider, UserRole.admin}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only rider/admin can mark delivered")

    if not _can_transition(order.status, target, is_paid=(order.payment_status == PaymentStatus.paid)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invalid status transition: {order.status.value} -> {target.value}",
        )

    prev = order.status
    order.status = target
    await db.commit()
    await db.refresh(order)

    try:
        rider_id = str(assignment.rider_id) if assignment else None
        rider_lat, rider_lng = await _get_rider_coords(str(order.id), rider_id)
        await publish_tracking_event(
            str(order.id),
            {
                "type": "status_change",
                "order_id": str(order.id),
                "status": order.status.value,
                "total": float(order.total),
                "rider_location": {"lat": rider_lat, "lng": rider_lng} if rider_lat is not None and rider_lng is not None else None,
                "eta_minutes": compute_eta_minutes(
                    order=order, rider_lat=rider_lat, rider_lng=rider_lng, avg_speed_kmh=settings.avg_city_speed_kmh
                ),
            },
        )
    except Exception:
        logger.exception("Failed to publish tracking event for order %s", order.id)

    if prev != OrderStatus.READY and target == OrderStatus.READY:
        try:
            await enqueue_dispatch_job(str(order.id))
        except Exception:
            logger.exception("Failed to enqueue dispatch job for order %s", order.id)

    return OrderOut.model_validate(order)


@router.get("/orders/{order_id}/track")
async def track_order(
    order_id: UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> StreamingResponse:
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    assignment = await _get_active_assignment(db, order_id)
    _ensure_order_access(order, current_user, assigned_rider_id=assignment.rider_id if assignment else None)

    rider_id = str(assignment.rider_id) if assignment else None
    initial_lat, initial_lng = await _get_rider_coords(str(order_id), rider_id)
    initial_snapshot = tracking_snapshot(
        order=order,
        rider_lat=initial_lat,
        rider_lng=initial_lng,
        avg_speed_kmh=settings.avg_city_speed_kmh,
    )

    async def event_stream() -> AsyncGenerator[str, None]:
        client = get_redis()
        pubsub = client.pubsub()
        channel = tracking_channel(str(order_id))
        await pubsub.subscribe(channel)
        last_lat, last_lng = initial_lat, initial_lng
        try:
            yield f"event: tracking\ndata: {json.dumps(initial_snapshot, default=str)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message is None:
                    yield ": keepalive\n\n"
                    continue
                if message.get("type") != "message":
                    continue
                data_raw = message.get("data")
                try:
                    payload = json.loads(data_raw) if isinstance(data_raw, str) else {"raw": str(data_raw)}
                except Exception:
                    payload = {"raw": str(data_raw)}

                # Update last known rider coords from location pings
                if payload.get("lat") is not None and payload.get("lng") is not None:
                    try:
                        last_lat = float(payload["lat"])
                        last_lng = float(payload["lng"])
                    except Exception:
                        pass

                # Refresh order state for ETA/status accuracy
                async with AsyncSessionLocal() as session:
                    fresh_order_q = await session.execute(select(Order).where(Order.id == order_id))
                    fresh_order = fresh_order_q.scalar_one_or_none()
                    if not fresh_order:
                        break
                    # if status change event includes status, prefer DB (source of truth)
                    out = {
                        "type": payload.get("type", "location_update"),
                        "order_id": str(fresh_order.id),
                        "status": fresh_order.status.value,
                        "total": float(fresh_order.total),
                        "rider_location": {"lat": last_lat, "lng": last_lng} if last_lat is not None and last_lng is not None else None,
                        "eta_minutes": compute_eta_minutes(
                            order=fresh_order,
                            rider_lat=last_lat,
                            rider_lng=last_lng,
                            avg_speed_kmh=settings.avg_city_speed_kmh,
                        ),
                        "source_event": payload,
                    }
                yield f"event: tracking\ndata: {json.dumps(out, default=str)}\n\n"
        except asyncio.CancelledError:
            # client disconnected
            pass
        finally:
            try:
                await pubsub.unsubscribe(channel)
                await pubsub.close()
            finally:
                await client.aclose()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _parse_signature_header(header: str) -> tuple[str, str]:
    parts = {}
    for item in header.split(","):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip()] = v.strip()
    t = parts.get("t")
    v1 = parts.get("v1")
    if not t or not v1:
        raise ValueError("Invalid signature header format")
    return t, v1


@router.post("/payments/webhook", response_model=PaymentWebhookResponse)
async def payment_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> PaymentWebhookResponse:
    if not x_signature:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing X-Signature header")

    raw_body = await request.body()
    try:
        t_str, v1 = _parse_signature_header(x_signature)
        ts = int(t_str)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed X-Signature header")

    now = int(time.time())
    if abs(now - ts) > settings.webhook_tolerance_seconds:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Stale or replayed signature")

    signed_payload = f"{t_str}.".encode("utf-8") + raw_body
    expected = hmac.new(settings.webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, v1):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    try:
        payload: dict[str, Any] = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON payload")

    event_id = payload.get("id")
    order_id_raw = payload.get("order_id")
    event_type = payload.get("type", "payment")
    status_value = payload.get("status", "paid")
    amount = payload.get("amount")
    if not isinstance(event_id, str) or not event_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing event id")
    if not isinstance(order_id_raw, str):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing order_id")
    try:
        order_id = UUID(order_id_raw)
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid order_id")
    if amount is None:
        amount_value = None
    else:
        try:
            amount_value = float(amount)
        except Exception:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid amount")

    existing_event_q = await db.execute(select(PaymentEvent).where(PaymentEvent.event_id == event_id))
    existing_event = existing_event_q.scalar_one_or_none()
    if existing_event:
        order_q = await db.execute(select(Order).where(Order.id == existing_event.order_id))
        ord_obj = order_q.scalar_one_or_none()
        if not ord_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found for event")
        return PaymentWebhookResponse(
            ok=True, event_id=event_id, order_id=ord_obj.id, payment_status=ord_obj.payment_status, duplicate=True
        )

    order_q = await db.execute(select(Order).where(Order.id == order_id))
    order = order_q.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    evt = PaymentEvent(
        order_id=order.id,
        event_id=event_id,
        event_type=str(event_type),
        amount=amount_value if amount_value is not None else float(order.total),
        payload=raw_body.decode("utf-8", errors="replace"),
    )
    db.add(evt)

    if str(status_value).lower() == "paid":
        order.payment_status = PaymentStatus.paid

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_event_q = await db.execute(select(PaymentEvent).where(PaymentEvent.event_id == event_id))
        existing_event = existing_event_q.scalar_one_or_none()
        if existing_event:
            order_q = await db.execute(select(Order).where(Order.id == existing_event.order_id))
            ord_obj = order_q.scalar_one_or_none()
            if ord_obj:
                return PaymentWebhookResponse(
                    ok=True, event_id=event_id, order_id=ord_obj.id, payment_status=ord_obj.payment_status, duplicate=True
                )
        raise

    await db.refresh(order)
    return PaymentWebhookResponse(ok=True, event_id=event_id, order_id=order.id, payment_status=order.payment_status, duplicate=False)
