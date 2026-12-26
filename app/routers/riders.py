import json
from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db
from app.deps import get_current_user, require_roles
from app.models import Assignment, AssignmentStatus, Offer, OfferStatus, Order, User, UserRole
from app.queue import enqueue_dispatch_job, get_redis
from app.schemas import (
    OfferAcceptResponse,
    RiderLocationResponse,
    RiderLocationUpdate,
    RiderOfferItem,
    RiderOffersResponse,
)

router = APIRouter(prefix="/api/riders", tags=["riders"])


def _ensure_rider_self_or_admin(current_user: User, rider_id: UUID) -> None:
    if current_user.role == UserRole.admin:
        return
    if current_user.role == UserRole.rider and current_user.id == rider_id:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed")


@router.post("/{rider_id}/location", response_model=RiderLocationResponse)
async def update_rider_location(
    rider_id: UUID,
    payload: RiderLocationUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(require_roles(UserRole.rider, UserRole.admin))],
) -> RiderLocationResponse:
    _ensure_rider_self_or_admin(current_user, rider_id)

    rider_q = await db.execute(select(User).where(User.id == rider_id, User.role == UserRole.rider))
    rider = rider_q.scalar_one_or_none()
    if not rider or not rider.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found")

    # Find active assignments for this rider (to publish tracking updates)
    assignments_q = await db.execute(
        select(Assignment.order_id).where(Assignment.rider_id == rider_id, Assignment.status == AssignmentStatus.active)
    )
    active_order_ids = [str(row[0]) for row in assignments_q.all()]

    client = get_redis()
    try:
        # GEOADD riders:geo lon lat member
        await client.geoadd(settings.rider_geo_key, (payload.lng, payload.lat, str(rider_id)))
        # 60-second TTL key so silent riders go offline
        await client.setex(f"rider:online:{rider_id}", settings.rider_online_ttl_seconds, "1")

        msg = json.dumps(
            {
                "rider_id": str(rider_id),
                "lat": payload.lat,
                "lng": payload.lng,
                "ts": datetime.now(timezone.utc).isoformat(),
            },
            separators=(",", ":"),
        )
        for order_id in active_order_ids:
            await client.publish(f"order:track:{order_id}", msg)
    finally:
        await client.aclose()

    return RiderLocationResponse(ok=True, rider_id=rider_id, lat=payload.lat, lng=payload.lng)


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def list_rider_offers(
    rider_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(require_roles(UserRole.rider, UserRole.admin))],
) -> RiderOffersResponse:
    _ensure_rider_self_or_admin(current_user, rider_id)

    now = datetime.now(timezone.utc)
    q = await db.execute(
        select(Offer).where(
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING,
            Offer.expires_at > now,
        ).order_by(Offer.created_at.asc())
    )
    offers = q.scalars().all()
    return RiderOffersResponse(offers=[RiderOfferItem(offer_id=o.id, order_id=o.order_id) for o in offers])


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=OfferAcceptResponse)
async def accept_offer(
    rider_id: UUID,
    offer_id: UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(require_roles(UserRole.rider, UserRole.admin))],
) -> OfferAcceptResponse:
    _ensure_rider_self_or_admin(current_user, rider_id)

    now = datetime.now(timezone.utc)
    requeue_order_id: str | None = None
    try:
        # Single DB transaction; lock order and rider rows with FOR UPDATE
        offer_q = await db.execute(
            select(Offer).where(Offer.id == offer_id, Offer.rider_id == rider_id).with_for_update()
        )
        offer = offer_q.scalar_one_or_none()
        if not offer:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found")

        order_q = await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())
        order = order_q.scalar_one_or_none()
        if not order:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

        rider_q = await db.execute(select(User).where(User.id == rider_id, User.role == UserRole.rider).with_for_update())
        rider = rider_q.scalar_one_or_none()
        if not rider or not rider.is_active:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found")

        if offer.status != OfferStatus.PENDING:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Offer is not pending")
        expires_at = offer.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= now:
            offer.status = OfferStatus.EXPIRED
            await db.commit()
            requeue_order_id = str(order.id)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Offer has expired")

        # Verify order is unassigned
        active_assign_q = await db.execute(
            select(Assignment.id).where(Assignment.order_id == order.id, Assignment.status == AssignmentStatus.active).with_for_update()
        )
        if active_assign_q.scalar_one_or_none() is not None:
            offer.status = OfferStatus.CANCELLED
            await db.commit()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order already assigned")

        # Verify rider capacity (active_orders < capacity)
        active_count_q = await db.execute(
            select(func.count()).select_from(Assignment).where(
                Assignment.rider_id == rider_id,
                Assignment.status == AssignmentStatus.active,
            )
        )
        active_count = int(active_count_q.scalar_one() or 0)
        if active_count >= rider.capacity:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Rider is at capacity")

        # Atomically accept offer, create assignment, expire competing offers
        offer.status = OfferStatus.ACCEPTED
        assignment = Assignment(order_id=order.id, rider_id=rider_id, status=AssignmentStatus.active)
        db.add(assignment)
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order already assigned")

        competing_q = await db.execute(
            select(Offer).where(
                Offer.order_id == order.id,
                Offer.id != offer.id,
                Offer.status == OfferStatus.PENDING,
            ).with_for_update()
        )
        for other in competing_q.scalars().all():
            other.status = OfferStatus.EXPIRED

        await db.commit()
        return OfferAcceptResponse(ok=True, order_id=offer.order_id, rider_id=rider_id, assignment_id=assignment.id)
    except HTTPException:
        await db.rollback()
        if requeue_order_id:
            try:
                await enqueue_dispatch_job(requeue_order_id)
            except Exception:
                pass
        raise
    except Exception:
        await db.rollback()
        raise
