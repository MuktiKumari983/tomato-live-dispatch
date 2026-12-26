from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Assignment, AssignmentStatus, Offer, OfferStatus, Order, OrderStatus, PaymentStatus, User
from app.queue import get_redis
from app.tracking import compute_eta_minutes


def _dt(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


async def _get_order(db: AsyncSession, order_id: UUID) -> Order | None:
    q = await db.execute(select(Order).where(Order.id == order_id))
    return q.scalar_one_or_none()


async def get_order_snapshot(order_id: str, db: AsyncSession) -> dict[str, Any]:
    oid = UUID(order_id)
    order = await _get_order(db, oid)
    if not order:
        return {"found": False, "order_id": str(order_id)}

    active_assignment_q = await db.execute(
        select(Assignment, User)
        .join(User, User.id == Assignment.rider_id)
        .where(Assignment.order_id == oid, Assignment.status == AssignmentStatus.active)
        .order_by(desc(Assignment.assigned_at))
    )
    row = active_assignment_q.first()
    active_assignment = None
    if row:
        assignment, rider = row[0], row[1]
        active_assignment = {
            "assignment_id": str(assignment.id),
            "rider_id": str(assignment.rider_id),
            "rider_email": rider.email,
            "status": assignment.status.value,
            "assigned_at": _dt(assignment.assigned_at),
            "updated_at": _dt(assignment.updated_at),
        }

    latest_offer_q = await db.execute(
        select(Offer).where(Offer.order_id == oid).order_by(desc(Offer.created_at))
    )
    latest_offer = latest_offer_q.scalars().first()
    pending_offer_q = await db.execute(
        select(Offer).where(Offer.order_id == oid, Offer.status == OfferStatus.PENDING).order_by(desc(Offer.created_at))
    )
    pending_offer = pending_offer_q.scalars().first()
    now = datetime.now(timezone.utc)

    def _offer(o: Offer | None) -> dict[str, Any] | None:
        if not o:
            return None
        return {
            "offer_id": str(o.id),
            "rider_id": str(o.rider_id),
            "status": o.status.value,
            "expires_at": _dt(o.expires_at),
            "created_at": _dt(o.created_at),
            "is_expired": bool(o.expires_at <= now and o.status == OfferStatus.PENDING),
        }

    return {
        "found": True,
        "order_id": str(order.id),
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "total": float(order.total),
        "created_at": _dt(order.created_at),
        "updated_at": _dt(order.updated_at),
        "pickup": {"lat": order.pickup_lat, "lng": order.pickup_lng},
        "dropoff": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "assigned_rider": (
            {"rider_id": active_assignment["rider_id"], "rider_email": active_assignment["rider_email"]}
            if active_assignment
            else None
        ),
        "active_assignment": active_assignment,
        "active_offer_state": {
            "has_pending_offer": pending_offer is not None and pending_offer.expires_at > now,
            "pending_offer": _offer(pending_offer),
            "latest_offer": _offer(latest_offer),
        },
    }


async def get_live_eta(order_id: str, db: AsyncSession) -> dict[str, Any]:
    oid = UUID(order_id)
    order = await _get_order(db, oid)
    if not order:
        return {"found": False, "order_id": str(order_id)}

    assignment_q = await db.execute(
        select(Assignment).where(Assignment.order_id == oid, Assignment.status == AssignmentStatus.active)
    )
    assignment = assignment_q.scalar_one_or_none()
    if not assignment:
        return {
            "found": True,
            "order_id": str(order.id),
            "status": order.status.value,
            "assigned_rider": None,
            "rider_online": False,
            "rider_coords": None,
            "eta_minutes": None,
            "reason": "no_active_assignment",
        }

    rider_id = str(assignment.rider_id)
    client = get_redis()
    try:
        pos = await client.geopos(settings.rider_geo_key, rider_id)
        online = await client.exists(f"rider:online:{rider_id}") == 1
    finally:
        await client.aclose()

    rider_coords = None
    lat = lng = None
    if pos and pos[0]:
        lng_raw, lat_raw = pos[0]
        lat, lng = float(lat_raw), float(lng_raw)
        rider_coords = {"lat": lat, "lng": lng}

    eta = compute_eta_minutes(order=order, rider_lat=lat, rider_lng=lng, avg_speed_kmh=settings.avg_city_speed_kmh)
    return {
        "found": True,
        "order_id": str(order.id),
        "status": order.status.value,
        "assigned_rider": {"rider_id": rider_id},
        "rider_online": bool(online),
        "rider_coords": rider_coords,
        "eta_minutes": eta,
        "eta_basis": (
            "pickup"
            if order.status in {OrderStatus.ACCEPTED, OrderStatus.READY}
            else "dropoff"
            if order.status == OrderStatus.PICKED_UP
            else None
        ),
    }


async def classify_delay_reason(order_id: str, db: AsyncSession) -> dict[str, Any]:
    snapshot = await get_order_snapshot(order_id, db)
    if not snapshot.get("found"):
        return {"found": False, "order_id": str(order_id), "delay_reason": "ORDER_NOT_FOUND"}

    eta = await get_live_eta(order_id, db)
    status = snapshot["status"]
    payment_status = snapshot["payment_status"]
    assigned = snapshot["assigned_rider"] is not None
    active_offer_state = snapshot["active_offer_state"]
    now = datetime.now(timezone.utc)
    created_at = datetime.fromisoformat(snapshot["created_at"]) if snapshot.get("created_at") else None
    age_seconds = (now - created_at).total_seconds() if created_at else 0

    if status == OrderStatus.DELIVERED.value:
        reason = "DELIVERED"
    elif status == OrderStatus.CANCELLED.value:
        reason = "CANCELLED"
    elif payment_status != PaymentStatus.paid.value and status in {OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value}:
        reason = "UNPAID_HOLD"
    elif status in {OrderStatus.PLACED.value, OrderStatus.ACCEPTED.value}:
        reason = "KITCHEN_PREP"
    elif status == OrderStatus.READY.value and not assigned:
        pending = active_offer_state.get("pending_offer")
        latest = active_offer_state.get("latest_offer")
        if pending and not pending.get("is_expired"):
            reason = "OFFER_PENDING_TIMEOUT"
        elif latest and latest.get("status") == OfferStatus.EXPIRED.value:
            reason = "NO_RIDER_AVAILABLE"
        elif age_seconds > settings.offer_ttl_seconds:
            reason = "NO_RIDER_AVAILABLE"
        else:
            reason = "NO_RIDER_AVAILABLE"
    elif status == OrderStatus.READY.value and assigned:
        reason = "ON_TRACK" if eta.get("rider_online") else "TRAFFIC_OR_TRANSIT"
    elif status == OrderStatus.PICKED_UP.value and assigned:
        if eta.get("rider_coords") is None:
            reason = "TRAFFIC_OR_TRANSIT"
        else:
            reason = "TRAFFIC_OR_TRANSIT" if eta.get("eta_minutes") is not None else "ON_TRACK"
    elif status == OrderStatus.PICKED_UP.value and not assigned:
        reason = "NO_RIDER_AVAILABLE"
    else:
        reason = "ON_TRACK"

    return {
        "found": True,
        "order_id": str(order_id),
        "delay_reason": reason,
        "status": status,
        "payment_status": payment_status,
        "assigned": assigned,
        "rider_online": eta.get("rider_online"),
        "has_pending_offer": active_offer_state.get("has_pending_offer"),
        "eta_minutes": eta.get("eta_minutes"),
    }


def build_grounded_answer(*, question: str, snapshot: dict[str, Any], eta: dict[str, Any], classification: dict[str, Any]) -> str:
    if not snapshot.get("found"):
        return f"Order {snapshot.get('order_id')} was not found."

    status = snapshot["status"]
    payment_status = snapshot["payment_status"]
    assigned = snapshot.get("assigned_rider")
    rider_loc = eta.get("rider_coords")
    eta_minutes = eta.get("eta_minutes")
    reason = classification.get("delay_reason")

    parts: list[str] = []
    parts.append(f"Order {snapshot['order_id']} is currently {status} (payment: {payment_status}).")

    if assigned:
        parts.append(f"Assigned rider: {assigned['rider_id']}.")
        if rider_loc:
            parts.append(f"Last known rider location: lat {rider_loc['lat']:.5f}, lng {rider_loc['lng']:.5f}.")
        else:
            parts.append("No current rider coordinates are available.")
        if eta_minutes is not None:
            parts.append(f"Estimated ETA: {eta_minutes} min.")
        else:
            parts.append("ETA is not available from current data.")
    else:
        parts.append("No rider is currently assigned.")

    reason_text = {
        "UNPAID_HOLD": "Delay reason: payment is not confirmed yet.",
        "KITCHEN_PREP": "Delay reason: the order is still in restaurant preparation/acceptance flow.",
        "NO_RIDER_AVAILABLE": "Delay reason: no rider is currently available/assigned for dispatch.",
        "OFFER_PENDING_TIMEOUT": "Delay reason: a rider offer is pending and may expire before assignment.",
        "TRAFFIC_OR_TRANSIT": "Delay reason: rider is assigned but transit/position data indicates it is still en route.",
        "ON_TRACK": "Delay reason: no delay signal detected from current state; order appears on track.",
        "DELIVERED": "Order is delivered.",
        "CANCELLED": "Order is cancelled.",
    }.get(reason, f"Delay reason: {reason}.")

    q = (question or "").lower()
    if "where" in q:
        if assigned and rider_loc:
            parts.insert(1, f"Current rider location is lat {rider_loc['lat']:.5f}, lng {rider_loc['lng']:.5f}.")
        elif assigned:
            parts.insert(1, "A rider is assigned, but current rider coordinates are unavailable.")
        else:
            parts.insert(1, "There is no assigned rider location yet.")
    if "why" in q or "late" in q or "delay" in q:
        parts.append(reason_text)
    elif reason_text not in parts:
        parts.append(reason_text)

    seen = set()
    out = []
    for p in parts:
        if p not in seen:
            out.append(p)
            seen.add(p)
    return " ".join(out)


async def answer_support_question(db: AsyncSession, *, order_id: str, question: str) -> dict[str, Any]:
    snapshot = await get_order_snapshot(order_id, db)
    eta = await get_live_eta(order_id, db)
    classification = await classify_delay_reason(order_id, db)
    facts = {
        "order_snapshot": snapshot,
        "live_eta": eta,
        "delay_classification": classification,
    }

    if settings.openai_api_key:
        try:
            import httpx

            tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "get_order_snapshot",
                        "description": "Get real order snapshot from DB/Redis-linked state",
                        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "get_live_eta",
                        "description": "Get live ETA and rider coordinates from Redis + DB",
                        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "classify_delay_reason",
                        "description": "Classify delay reason from real system state",
                        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
                    },
                },
            ]

            tool_map = {
                "get_order_snapshot": snapshot,
                "get_live_eta": eta,
                "classify_delay_reason": classification,
            }

            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"},
                    json={
                        "model": settings.openai_model,
                        "messages": [
                            {
                                "role": "system",
                                "content": (
                                    "You are a support assistant. Answer ONLY using tool outputs. "
                                    "Never invent order status, rider assignment, location, or ETA. "
                                    "If data is missing, say it is unavailable."
                                ),
                            },
                            {"role": "user", "content": f"Order ID: {order_id}\nQuestion: {question}"},
                        ],
                        "tools": tools,
                        "tool_choice": "auto",
                        "temperature": 0,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                msg = data["choices"][0]["message"]
                tool_calls = msg.get("tool_calls") or []
                if tool_calls:
                    messages = [
                        {
                            "role": "system",
                            "content": (
                                "You are a support assistant. Answer ONLY using tool outputs. "
                                "Never invent order status, rider assignment, location, or ETA. "
                                "If data is missing, say it is unavailable."
                            ),
                        },
                        {"role": "user", "content": f"Order ID: {order_id}\nQuestion: {question}"},
                        msg,
                    ]
                    for tc in tool_calls:
                        name = tc["function"]["name"]
                        if name in tool_map:
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "name": name,
                                    "content": json.dumps(tool_map[name], default=str),
                                }
                            )
                    resp2 = await client.post(
                        f"{settings.openai_base_url.rstrip('/')}/chat/completions",
                        headers={"Authorization": f"Bearer {settings.openai_api_key}", "Content-Type": "application/json"},
                        json={"model": settings.openai_model, "messages": messages, "temperature": 0},
                    )
                    resp2.raise_for_status()
                    data2 = resp2.json()
                    answer = (data2["choices"][0]["message"].get("content") or "").strip()
                    if answer:
                        return {
                            "order_id": str(order_id),
                            "delay_reason": classification.get("delay_reason", "UNKNOWN"),
                            "answer": answer,
                            "facts": facts,
                        }
        except Exception:
            pass

    answer = build_grounded_answer(question=question, snapshot=snapshot, eta=eta, classification=classification)
    return {
        "order_id": str(order_id),
        "delay_reason": classification.get("delay_reason", "UNKNOWN"),
        "answer": answer,
        "facts": facts,
    }
