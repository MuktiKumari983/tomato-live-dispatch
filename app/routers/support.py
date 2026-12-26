from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import get_current_user
from app.models import Assignment, AssignmentStatus, Order, User, UserRole
from app.schemas import SupportAskRequest, SupportAskResponse
from app.support import answer_support_question

router = APIRouter(prefix="/api/support", tags=["support"])


def _ensure_order_access(order: Order, user: User, *, assigned_rider_id: UUID | None = None) -> None:
    if user.role == UserRole.admin:
        return
    if user.role == UserRole.customer and order.customer_id == user.id:
        return
    if user.role == UserRole.restaurant and order.restaurant_id == user.id:
        return
    if user.role == UserRole.rider and assigned_rider_id is not None and user.id == assigned_rider_id:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to access this order")


@router.post("/ask", response_model=SupportAskResponse)
async def ask_support(
    payload: SupportAskRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> SupportAskResponse:
    order_q = await db.execute(select(Order).where(Order.id == payload.order_id))
    order = order_q.scalar_one_or_none()
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")

    assignment_q = await db.execute(
        select(Assignment).where(Assignment.order_id == order.id, Assignment.status == AssignmentStatus.active)
    )
    assignment = assignment_q.scalar_one_or_none()
    _ensure_order_access(order, current_user, assigned_rider_id=assignment.rider_id if assignment else None)

    result = await answer_support_question(db, order_id=str(order.id), question=payload.question)
    return SupportAskResponse(**result)
