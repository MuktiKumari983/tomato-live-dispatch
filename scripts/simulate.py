import asyncio
import hashlib
import hmac
import json
import os
import random
import time
from dataclasses import dataclass

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "dev-webhook-secret")


def sign_webhook(raw_body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@dataclass
class Actor:
    role: str
    token: str
    user_id: str
    email: str


async def get_actors(client: httpx.AsyncClient) -> dict[str, Actor]:
    r = await client.post(f"{BASE_URL}/api/eval/actors")
    r.raise_for_status()
    out = {}
    for a in r.json():
        out[a["role"]] = Actor(role=a["role"], token=a["token"], user_id=a["user_id"], email=a["email"])
    return out


async def create_order(client: httpx.AsyncClient, customer: Actor, idx: int) -> str:
    payload = {
        "total": round(100 + (idx % 50) + random.random(), 2),
        "pickup_lat": 12.9716 + random.uniform(-0.03, 0.03),
        "pickup_lng": 77.5946 + random.uniform(-0.03, 0.03),
        "dropoff_lat": 12.9352 + random.uniform(-0.03, 0.03),
        "dropoff_lng": 77.6245 + random.uniform(-0.03, 0.03),
    }
    r = await client.post(
        f"{BASE_URL}/api/orders",
        headers={"Authorization": f"Bearer {customer.token}", "Idempotency-Key": f"sim-order-{idx}"},
        json=payload,
    )
    r.raise_for_status()
    return r.json()["id"]


async def mark_paid(client: httpx.AsyncClient, order_id: str, amount: float = 150.0) -> None:
    body = json.dumps({"id": f"evt_sim_{order_id}", "order_id": order_id, "type": "payment_succeeded", "status": "paid", "amount": amount}).encode()
    r = await client.post(f"{BASE_URL}/api/payments/webhook", content=body, headers={"X-Signature": sign_webhook(body), "Content-Type": "application/json"})
    r.raise_for_status()


async def set_status(client: httpx.AsyncClient, token: str, order_id: str, status: str) -> httpx.Response:
    return await client.post(
        f"{BASE_URL}/api/orders/{order_id}/status",
        headers={"Authorization": f"Bearer {token}"},
        json={"status": status},
    )


async def register_rider(client: httpx.AsyncClient, idx: int) -> Actor:
    email = f"sim-rider-{idx}-{int(time.time())}-{random.randint(1000,9999)}@example.com"
    password = "pass12345"
    r = await client.post(f"{BASE_URL}/api/auth/register", json={"email": email, "password": password, "role": "rider", "capacity": 2})
    r.raise_for_status()
    rider = r.json()
    login = await client.post(f"{BASE_URL}/api/auth/login", json={"email": email, "password": password})
    login.raise_for_status()
    token = login.json()["access_token"]
    return Actor(role="rider", token=token, user_id=rider["id"], email=email)


async def rider_ping_loop(client: httpx.AsyncClient, rider: Actor, stop: asyncio.Event) -> None:
    lat = 12.9716 + random.uniform(-0.05, 0.05)
    lng = 77.5946 + random.uniform(-0.05, 0.05)
    while not stop.is_set():
        lat += random.uniform(-0.001, 0.001)
        lng += random.uniform(-0.001, 0.001)
        try:
            await client.post(
                f"{BASE_URL}/api/riders/{rider.user_id}/location",
                headers={"Authorization": f"Bearer {rider.token}"},
                json={"lat": lat, "lng": lng},
            )
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except asyncio.TimeoutError:
            pass


async def accept_offers_loop(client: httpx.AsyncClient, riders: list[Actor], stop: asyncio.Event, stats: dict) -> None:
    accepted_orders: set[str] = stats.setdefault("accepted_orders_set", set())
    lock = asyncio.Lock()
    while not stop.is_set():
        for rider in riders:
            try:
                r = await client.get(f"{BASE_URL}/api/riders/{rider.user_id}/offers", headers={"Authorization": f"Bearer {rider.token}"})
                if r.status_code != 200:
                    continue
                offers = r.json().get("offers", [])
                for off in offers:
                    resp = await client.post(
                        f"{BASE_URL}/api/riders/{rider.user_id}/offers/{off['offer_id']}/accept",
                        headers={"Authorization": f"Bearer {rider.token}"},
                    )
                    stats["accept_attempts"] += 1
                    if resp.status_code == 200:
                        body = resp.json()
                        oid = body["order_id"]
                        async with lock:
                            if oid in accepted_orders:
                                stats["double_assignments"] += 1
                            accepted_orders.add(oid)
                        stats["accept_success"] += 1
                    else:
                        stats["accept_rejected"] += 1
            except Exception:
                pass
        await asyncio.sleep(1)


async def track_sample_eta(client: httpx.AsyncClient, customer: Actor, order_id: str, stats: dict) -> None:
    try:
        async with client.stream(
            "GET",
            f"{BASE_URL}/api/orders/{order_id}/track",
            headers={"Authorization": f"Bearer {customer.token}"},
            timeout=10.0,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    payload = json.loads(line[6:])
                    if "eta_minutes" in payload:
                        eta = payload["eta_minutes"]
                        if eta is None or (isinstance(eta, int) and eta >= 1):
                            stats["eta_seen"] += 1
                            stats.setdefault("eta_samples", []).append({"order_id": order_id, "eta_minutes": eta})
                        else:
                            stats["invalid_etas"] += 1
                        return
    except Exception:
        pass


async def main() -> None:
    stats = {
        "accept_attempts": 0,
        "accept_success": 0,
        "accept_rejected": 0,
        "eta_seen": 0,
        "invalid_etas": 0,
        "double_assignments": 0,
        "accepted_orders_set": set(),
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        actors = await get_actors(client)
        customer = actors["customer"]
        restaurant = actors["restaurant"]

        riders = [await register_rider(client, i) for i in range(100)]
        stop = asyncio.Event()
        ping_tasks = [asyncio.create_task(rider_ping_loop(client, r, stop)) for r in riders]
        accept_task = asyncio.create_task(accept_offers_loop(client, riders, stop, stats))

        await asyncio.sleep(2)

        order_ids = []
        for i in range(200):
            oid = await create_order(client, customer, i)
            order_ids.append(oid)
            await mark_paid(client, oid)
            ra = await set_status(client, restaurant.token, oid, "ACCEPTED")
            if ra.status_code >= 400:
                continue
            rr = await set_status(client, restaurant.token, oid, "READY")
            if rr.status_code >= 400:
                continue
            if i % 25 == 0:
                await asyncio.sleep(0.2)

        await asyncio.sleep(20)

        for oid in order_ids[:10]:
            await track_sample_eta(client, customer, oid, stats)

        stop.set()
        await accept_task
        await asyncio.gather(*ping_tasks, return_exceptions=True)

    accepted_orders = sorted(stats.pop("accepted_orders_set"))
    summary = {
        "stats": stats,
        "orders_created": len(order_ids),
        "riders": len(riders),
        "unique_orders_accepted": len(accepted_orders),
    }
    print(json.dumps(summary, indent=2))

    assert stats["double_assignments"] == 0, f"Double assignments detected: {stats['double_assignments']}"
    assert stats["invalid_etas"] == 0, f"Invalid ETAs detected: {stats['invalid_etas']}"
    assert stats["eta_seen"] >= 1, "No valid ETA samples observed"


if __name__ == "__main__":
    asyncio.run(main())
