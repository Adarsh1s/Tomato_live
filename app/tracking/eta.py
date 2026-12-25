import math
from datetime import UTC, datetime

from app.config import settings


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def travel_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dist_km = haversine_km(lat1, lng1, lat2, lng2)
    effective_km = dist_km * settings.road_detour_factor
    return (effective_km / settings.rider_speed_kmh) * 60.0


def compute_eta_minutes(
    status: str,
    accepted_at: datetime | None,
    rest_lat: float,
    rest_lng: float,
    drop_lat: float,
    drop_lng: float,
    rider_pos: tuple[float, float] | None = None,
    now: datetime | None = None,
) -> int | None:
    if status in ("DELIVERED", "CANCELLED"):
        return 0
    current = now or datetime.now(UTC)

    if accepted_at is not None:
        elapsed_min = max(0.0, (current - accepted_at).total_seconds() / 60.0)
        prep_left = max(0.0, settings.prep_time_minutes - elapsed_min)
    else:
        prep_left = float(settings.prep_time_minutes)

    rest_to_cust = travel_minutes(rest_lat, rest_lng, drop_lat, drop_lng)

    if status == "PICKED_UP":
        if rider_pos is not None:
            r_lat, r_lng = rider_pos
            return max(1, round(travel_minutes(r_lat, r_lng, drop_lat, drop_lng)))
        return max(1, round(rest_to_cust))

    if rider_pos is not None:
        r_lat, r_lng = rider_pos
        rider_to_rest = travel_minutes(r_lat, r_lng, rest_lat, rest_lng)
        return max(1, round(max(prep_left, rider_to_rest) + rest_to_cust))

    return max(1, round(max(prep_left, float(settings.assumed_pickup_minutes)) + rest_to_cust))
