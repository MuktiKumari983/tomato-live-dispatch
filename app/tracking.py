import math
from typing import Any, Optional

from app.models import Order, OrderStatus


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def compute_eta_minutes(
    *,
    order: Order,
    rider_lat: Optional[float],
    rider_lng: Optional[float],
    avg_speed_kmh: float,
) -> Optional[int]:
    if rider_lat is None or rider_lng is None or avg_speed_kmh <= 0:
        return None

    dest_lat = dest_lng = None
    if order.status in {OrderStatus.ACCEPTED, OrderStatus.READY}:
        dest_lat, dest_lng = order.pickup_lat, order.pickup_lng
    elif order.status == OrderStatus.PICKED_UP:
        dest_lat, dest_lng = order.dropoff_lat, order.dropoff_lng
    else:
        return None

    if dest_lat is None or dest_lng is None:
        return None

    dist_km = haversine_km(rider_lat, rider_lng, dest_lat, dest_lng)
    minutes = (dist_km / avg_speed_kmh) * 60
    return max(1, int(math.ceil(minutes)))


def tracking_snapshot(
    *,
    order: Order,
    rider_lat: Optional[float],
    rider_lng: Optional[float],
    avg_speed_kmh: float,
) -> dict[str, Any]:
    return {
        "type": "snapshot",
        "order_id": str(order.id),
        "status": order.status.value,
        "total": float(order.total),
        "rider_location": (
            {"lat": rider_lat, "lng": rider_lng}
            if rider_lat is not None and rider_lng is not None
            else None
        ),
        "eta_minutes": compute_eta_minutes(
            order=order, rider_lat=rider_lat, rider_lng=rider_lng, avg_speed_kmh=avg_speed_kmh
        ),
    }
