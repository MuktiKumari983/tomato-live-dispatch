"""Live pre-flight smoke check for Tomato Live.

Usage:
    python scripts/smoke_check.py

Env:
    BASE_URL        default http://localhost:8000
    WEBHOOK_SECRET  default dev-webhook-secret
"""

import hashlib
import hmac
import json
import os
import time
from uuid import uuid4

import httpx

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "dev-webhook-secret")


def sign_webhook(raw_body: bytes, ts: int | None = None) -> str:
    t = int(time.time()) if ts is None else ts
    sig = hmac.new(WEBHOOK_SECRET.encode("utf-8"), f"{t}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def check(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(label)
    print(f"OK  {label}")


def main() -> None:
    with httpx.Client(base_url=BASE_URL, timeout=20.0) as c:
        r = c.get("/health")
        check(r.status_code == 200 and r.json().get("status") == "ok", "GET /health")

        r = c.get("/docs")
        check(r.status_code == 200 and "swagger" in r.text.lower(), "GET /docs")

        r = c.get("/openapi.json")
        check(r.status_code == 200 and "/api/payments/webhook" in r.json().get("paths", {}), "GET /openapi.json")

        r = c.post("/api/eval/actors")
        check(r.status_code == 200, "POST /api/eval/actors (EVAL_MODE)")
        actors = {a["role"]: a for a in r.json()}
        check({"customer", "restaurant", "rider", "admin"} <= set(actors), "eval actor roles")
        customer, restaurant, rider = actors["customer"], actors["restaurant"], actors["rider"]

        idem = f"smoke-{uuid4()}"
        r = c.post(
            "/api/orders",
            headers={**auth(customer["token"]), "Idempotency-Key": idem},
            json={
                "total": 199.0,
                "pickup_lat": 12.9716,
                "pickup_lng": 77.5946,
                "dropoff_lat": 12.9352,
                "dropoff_lng": 77.6245,
            },
        )
        check(r.status_code == 201, "POST /api/orders")
        order = r.json()
        check(all(k in order for k in ("id", "status", "total")), "order JSON includes id/status/total")
        order_id = order["id"]

        r = c.post("/api/orders", headers={**auth(customer["token"]), "Idempotency-Key": idem}, json={"total": 199.0})
        check(r.status_code == 200 and r.json()["id"] == order_id, "order idempotency")

        r = c.get(f"/api/orders/{order_id}", headers=auth(customer["token"]))
        check(r.status_code == 200 and all(k in r.json() for k in ("id", "status", "total")), "GET /api/orders/{id}")

        r = c.post(
            "/api/riders/{id}/location".format(id=rider["user_id"]),
            headers=auth(rider["token"]),
            json={"lat": 12.9716, "lng": 77.5946},
        )
        check(r.status_code == 200 and r.json().get("ok") is True, "POST /api/riders/{id}/location")

        r = c.get(f"/api/riders/{rider['user_id']}/offers", headers=auth(rider["token"]))
        check(r.status_code == 200 and set(r.json()) == {"offers"}, "GET /api/riders/{id}/offers shape")
        if r.json()["offers"]:
            check(
                all(set(o) == {"offer_id", "order_id"} for o in r.json()["offers"]),
                "offer item keys offer_id/order_id",
            )

        event_id = f"evt_smoke_{uuid4()}"
        body = json.dumps(
            {"id": event_id, "order_id": order_id, "type": "payment_succeeded", "status": "paid", "amount": 199.0}
        ).encode()
        r = c.post("/api/payments/webhook", content=body, headers={"X-Signature": sign_webhook(body), "Content-Type": "application/json"})
        check(r.status_code == 200 and r.json().get("duplicate") is False and r.json().get("payment_status") == "paid", "POST /api/payments/webhook valid")

        r = c.post("/api/payments/webhook", content=body, headers={"X-Signature": sign_webhook(body), "Content-Type": "application/json"})
        check(r.status_code == 200 and r.json().get("duplicate") is True, "webhook idempotent replay")

        r = c.post("/api/payments/webhook", content=body, headers={"X-Signature": sign_webhook(body, ts=int(time.time()) - 9999), "Content-Type": "application/json"})
        check(r.status_code == 400, "webhook stale signature rejected")

        r = c.post("/api/payments/webhook", content=body, headers={"X-Signature": "t=123,v1=bad", "Content-Type": "application/json"})
        check(r.status_code in (400, 401), "webhook forged signature rejected")

        r = c.post(f"/api/orders/{order_id}/status", headers=auth(restaurant["token"]), json={"status": "ACCEPTED"})
        check(r.status_code == 200 and r.json()["status"] == "ACCEPTED", "order -> ACCEPTED")
        r = c.post(f"/api/orders/{order_id}/status", headers=auth(restaurant["token"]), json={"status": "READY"})
        check(r.status_code == 200 and r.json()["status"] == "READY", "order -> READY (dispatch enqueued)")

        with c.stream("GET", f"/api/orders/{order_id}/track", headers=auth(customer["token"])) as sse:
            check(sse.status_code == 200 and "text/event-stream" in sse.headers.get("content-type", ""), "GET /api/orders/{id}/track SSE")
            data = None
            for line in sse.iter_lines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    break
            check(data is not None and all(k in data for k in ("order_id", "status", "total")), "SSE initial snapshot shape")
            check(data.get("order_id") == order_id, "SSE snapshot matches order")

    print("\nALL SMOKE CHECKS PASSED")


if __name__ == "__main__":
    main()
