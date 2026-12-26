import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select

# Configure test env before importing app modules
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("WEBHOOK_SECRET", "test-webhook-secret")
os.environ.setdefault("EVAL_MODE", "true")

from app.config import settings  # noqa: E402
from app.db import AsyncSessionLocal, Base, engine  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Assignment, AssignmentStatus, Offer, OfferStatus, Order, OrderStatus, PaymentStatus, User, UserRole  # noqa: E402
from app.queue import get_redis  # noqa: E402
from app.security import get_password_hash  # noqa: E402


class FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.geo: dict[str, dict[str, tuple[float, float]]] = {}
        self.lists: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []

    async def geoadd(self, key, values):
        # values is (lng, lat, member)
        lng, lat, member = values
        self.geo.setdefault(key, {})[str(member)] = (float(lng), float(lat))
        return 1

    async def geopos(self, key, member):
        m = self.geo.get(key, {}).get(str(member))
        if not m:
            return [None]
        lng, lat = m
        return [(lng, lat)]

    async def exists(self, key):
        return 1 if key in self.store else 0

    async def setex(self, key, ttl, value):
        self.store[key] = str(value)
        return True

    async def publish(self, channel, message):
        self.published.append((channel, message))
        return 1

    async def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def aclose(self):
        return None

    # minimal pubsub API not needed in these tests


@pytest_asyncio.fixture
async def app(monkeypatch):
    # fresh sqlite file db per test session file is fine; schema reset per test
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    fake = FakeRedis()
    monkeypatch.setattr("app.queue.get_redis", lambda: fake)
    monkeypatch.setattr("app.routers.riders.get_redis", lambda: fake)
    monkeypatch.setattr("app.routers.orders.get_redis", lambda: fake)
    monkeypatch.setattr("app.support.get_redis", lambda: fake)

    application = create_app()
    yield application

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


@pytest_asyncio.fixture
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _create_user(*, email: str, role: UserRole, password: str = "pass12345", capacity: int = 1) -> User:
    async with AsyncSessionLocal() as session:
        user = User(email=email, hashed_password=get_password_hash(password), role=role, is_active=True, capacity=capacity)
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _login(client: httpx.AsyncClient, email: str, password: str = "pass12345") -> str:
    r = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create_order_for_customer(client: httpx.AsyncClient, customer_token: str, *, idem: str = "idem-1") -> dict:
    r = await client.post(
        "/api/orders",
        headers={**_auth(customer_token), "Idempotency-Key": idem},
        json={"total": 199.0, "pickup_lat": 12.9716, "pickup_lng": 77.5946, "dropoff_lat": 12.9352, "dropoff_lng": 77.6245},
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _set_order_ready(order_id: str) -> None:
    async with AsyncSessionLocal() as session:
        q = await session.execute(select(Order))
        order = next(o for o in q.scalars().all() if str(o.id) == order_id)
        order.status = OrderStatus.READY
        order.payment_status = PaymentStatus.paid
        await session.commit()


async def _create_offer(*, order_id: str, rider_id: str, expires_in_seconds: int = 30) -> Offer:
    async with AsyncSessionLocal() as session:
        orders = (await session.execute(select(Order))).scalars().all()
        users = (await session.execute(select(User))).scalars().all()
        order = next(o for o in orders if str(o.id) == order_id)
        rider = next(u for u in users if str(u.id) == rider_id)
        offer = Offer(
            order_id=order.id,
            rider_id=rider.id,
            status=OfferStatus.PENDING,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds),
        )
        session.add(offer)
        await session.commit()
        await session.refresh(offer)
        return offer


def _sign_webhook(raw_body: bytes, *, secret: str, ts: int | None = None) -> str:
    t = int(time.time()) if ts is None else ts
    sig = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


@pytest.mark.asyncio
async def test_concurrent_accept_same_offer_one_wins(client):
    customer = await _create_user(email="c1@example.com", role=UserRole.customer)
    r1 = await _create_user(email="r1@example.com", role=UserRole.rider)
    cust_token = await _login(client, customer.email)
    r1_token = await _login(client, r1.email)

    order = await _create_order_for_customer(client, cust_token, idem="idem-concurrent-1")
    await _set_order_ready(order["id"])
    offer = await _create_offer(order_id=order["id"], rider_id=str(r1.id))

    async def accept():
        return await client.post(f"/api/riders/{r1.id}/offers/{offer.id}/accept", headers=_auth(r1_token))

    resp1, resp2 = await asyncio.gather(accept(), accept())
    statuses = sorted([resp1.status_code, resp2.status_code])
    assert statuses == [200, 409]

    async with AsyncSessionLocal() as session:
        count = await session.execute(select(func.count()).select_from(Assignment).where(Assignment.order_id == offer.order_id))
        assert int(count.scalar_one()) == 1


@pytest.mark.asyncio
async def test_concurrent_accept_competing_offers_same_order_one_wins(client):
    customer = await _create_user(email="c1b@example.com", role=UserRole.customer)
    r1 = await _create_user(email="r1b@example.com", role=UserRole.rider)
    r2 = await _create_user(email="r2b@example.com", role=UserRole.rider)
    cust_token = await _login(client, customer.email)
    r1_token = await _login(client, r1.email)
    r2_token = await _login(client, r2.email)

    order = await _create_order_for_customer(client, cust_token, idem="idem-concurrent-2")
    await _set_order_ready(order["id"])
    offer1 = await _create_offer(order_id=order["id"], rider_id=str(r1.id))
    offer2 = await _create_offer(order_id=order["id"], rider_id=str(r2.id))

    resp1, resp2 = await asyncio.gather(
        client.post(f"/api/riders/{r1.id}/offers/{offer1.id}/accept", headers=_auth(r1_token)),
        client.post(f"/api/riders/{r2.id}/offers/{offer2.id}/accept", headers=_auth(r2_token)),
    )
    assert sorted([resp1.status_code, resp2.status_code]) == [200, 409]

    async with AsyncSessionLocal() as session:
        count = await session.execute(select(func.count()).select_from(Assignment).where(Assignment.order_id == offer1.order_id))
        assert int(count.scalar_one()) == 1


@pytest.mark.asyncio
async def test_rider_capacity_rejects_extra_concurrent_accepts(client):
    customer = await _create_user(email="c2@example.com", role=UserRole.customer)
    rider = await _create_user(email="caprider@example.com", role=UserRole.rider, capacity=1)
    cust_token = await _login(client, customer.email)
    rider_token = await _login(client, rider.email)

    order1 = await _create_order_for_customer(client, cust_token, idem="idem-cap-1")
    order2 = await _create_order_for_customer(client, cust_token, idem="idem-cap-2")
    await _set_order_ready(order1["id"])
    await _set_order_ready(order2["id"])
    offer1 = await _create_offer(order_id=order1["id"], rider_id=str(rider.id))
    offer2 = await _create_offer(order_id=order2["id"], rider_id=str(rider.id))

    r1, r2 = await asyncio.gather(
        client.post(f"/api/riders/{rider.id}/offers/{offer1.id}/accept", headers=_auth(rider_token)),
        client.post(f"/api/riders/{rider.id}/offers/{offer2.id}/accept", headers=_auth(rider_token)),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]

    async with AsyncSessionLocal() as session:
        active = await session.execute(
            select(func.count()).select_from(Assignment).where(
                Assignment.rider_id == rider.id, Assignment.status == AssignmentStatus.active
            )
        )
        assert int(active.scalar_one()) == 1


@pytest.mark.asyncio
async def test_accept_expired_offer_rejected_and_requeued(client, monkeypatch):
    customer = await _create_user(email="c3@example.com", role=UserRole.customer)
    rider = await _create_user(email="r3@example.com", role=UserRole.rider)
    cust_token = await _login(client, customer.email)
    rider_token = await _login(client, rider.email)
    order = await _create_order_for_customer(client, cust_token, idem="idem-exp-1")
    await _set_order_ready(order["id"])
    offer = await _create_offer(order_id=order["id"], rider_id=str(rider.id), expires_in_seconds=-5)

    resp = await client.post(f"/api/riders/{rider.id}/offers/{offer.id}/accept", headers=_auth(rider_token))
    assert resp.status_code == 409

    async with AsyncSessionLocal() as session:
        oq = await session.execute(select(Offer).where(Offer.id == offer.id))
        off = oq.scalar_one()
        assert off.status == OfferStatus.EXPIRED

    # simulate reaper: expired pending offers should be re-queued
    fake = FakeRedis()

    async def _fake_get_redis():
        return fake

    monkeypatch.setattr("worker.dispatch.get_redis", _fake_get_redis)
    # make the existing offer pending+expired again for the reaper path
    async with AsyncSessionLocal() as session:
        q2 = await session.execute(select(Order))
        ord_obj = next(o for o in q2.scalars().all() if str(o.id) == order["id"])
        ord_obj.status = OrderStatus.READY
        off_q = await session.execute(select(Offer).where(Offer.id == offer.id))
        off_obj = off_q.scalar_one()
        off_obj.status = OfferStatus.PENDING
        off_obj.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await session.commit()
    from worker import dispatch as dispatch_worker
    await dispatch_worker.reap_expired_offers()
    assert any("dispatch:jobs" == k for k in fake.lists.keys())


@pytest.mark.asyncio
async def test_duplicate_order_idempotency_key_returns_same_order(client):
    customer = await _create_user(email="c4@example.com", role=UserRole.customer)
    cust_token = await _login(client, customer.email)
    payload = {"total": 123.45, "pickup_lat": 12.9, "pickup_lng": 77.5}
    headers = {**_auth(cust_token), "Idempotency-Key": "same-key-123"}
    r1 = await client.post("/api/orders", headers=headers, json=payload)
    r2 = await client.post("/api/orders", headers=headers, json=payload)
    assert r1.status_code == 201
    assert r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]


@pytest.mark.asyncio
async def test_webhook_signature_forged_stale_replay(client):
    customer = await _create_user(email="c5@example.com", role=UserRole.customer)
    cust_token = await _login(client, customer.email)
    order = await _create_order_for_customer(client, cust_token, idem="idem-pay-1")

    body = json.dumps({"id": "evt_1", "order_id": order["id"], "type": "payment_succeeded", "status": "paid", "amount": 199.0}).encode()
    # forged
    bad = await client.post("/api/payments/webhook", content=body, headers={"X-Signature": "t=123,v1=bad", "Content-Type": "application/json"})
    assert bad.status_code in (400, 401)

    # stale
    stale_sig = _sign_webhook(body, secret=settings.webhook_secret, ts=int(time.time()) - 9999)
    stale = await client.post("/api/payments/webhook", content=body, headers={"X-Signature": stale_sig, "Content-Type": "application/json"})
    assert stale.status_code == 400

    # valid
    good_sig = _sign_webhook(body, secret=settings.webhook_secret)
    ok = await client.post("/api/payments/webhook", content=body, headers={"X-Signature": good_sig, "Content-Type": "application/json"})
    assert ok.status_code == 200
    assert ok.json()["duplicate"] is False

    # replay same event id
    replay = await client.post("/api/payments/webhook", content=body, headers={"X-Signature": _sign_webhook(body, secret=settings.webhook_secret), "Content-Type": "application/json"})
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True

    async with AsyncSessionLocal() as session:
        oq = await session.execute(select(Order))
        ord_obj = next(o for o in oq.scalars().all() if str(o.id) == order["id"])
        assert ord_obj.payment_status == PaymentStatus.paid
