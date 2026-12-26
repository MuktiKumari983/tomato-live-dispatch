from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from app.models import AssignmentStatus, OfferStatus, OrderStatus, PaymentStatus, UserRole


class ErrorResponse(BaseModel):
    error: dict[str, Any]


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    role: UserRole
    capacity: int = Field(default=1, ge=1)


class UserOut(BaseModel):
    id: UUID
    email: EmailStr
    role: UserRole
    is_active: bool
    capacity: int
    created_at: datetime

    model_config = {"from_attributes": True}


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class OrderCreate(BaseModel):
    restaurant_id: Optional[UUID] = None
    total: float = Field(gt=0)
    pickup_lat: Optional[float] = Field(default=None, ge=-90, le=90)
    pickup_lng: Optional[float] = Field(default=None, ge=-180, le=180)
    dropoff_lat: Optional[float] = Field(default=None, ge=-90, le=90)
    dropoff_lng: Optional[float] = Field(default=None, ge=-180, le=180)


class OrderOut(BaseModel):
    id: UUID
    customer_id: UUID
    restaurant_id: Optional[UUID]
    status: OrderStatus
    total: float
    payment_status: PaymentStatus
    idempotency_key: Optional[str]
    pickup_lat: Optional[float]
    pickup_lng: Optional[float]
    dropoff_lat: Optional[float]
    dropoff_lng: Optional[float]
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class PaymentWebhookResponse(BaseModel):
    ok: bool
    event_id: str
    order_id: UUID
    payment_status: PaymentStatus
    duplicate: bool = False


class PaymentEventOut(BaseModel):
    id: UUID
    order_id: UUID
    event_id: str
    event_type: str
    amount: float
    payload: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


class OfferCreate(BaseModel):
    order_id: UUID
    rider_id: UUID
    expires_at: datetime


class OfferOut(BaseModel):
    id: UUID
    order_id: UUID
    rider_id: UUID
    status: OfferStatus
    expires_at: datetime
    created_at: datetime

    model_config = {"from_attributes": True}


class RiderOfferItem(BaseModel):
    offer_id: UUID
    order_id: UUID


class RiderOffersResponse(BaseModel):
    offers: list[RiderOfferItem]


class RiderLocationUpdate(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class RiderLocationResponse(BaseModel):
    ok: bool
    rider_id: UUID
    lat: float
    lng: float


class AssignmentOut(BaseModel):
    id: UUID
    order_id: UUID
    rider_id: UUID
    status: AssignmentStatus
    assigned_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class OfferAcceptResponse(BaseModel):
    ok: bool
    order_id: UUID
    rider_id: UUID
    assignment_id: UUID


class SupportAskRequest(BaseModel):
    order_id: UUID
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: str
    delay_reason: str
    answer: str
    facts: dict[str, Any]


class ActorInfo(BaseModel):
    role: str
    email: str
    password: str
    token: str
    user_id: UUID
