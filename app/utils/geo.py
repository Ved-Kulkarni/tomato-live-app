import math

EARTH_RADIUS_METERS = 6_371_000.0
DEFAULT_SPEED_KMH = 25.0


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)

    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return EARTH_RADIUS_METERS * c


def estimate_eta_seconds(distance_m: float, speed_kmh: float = DEFAULT_SPEED_KMH) -> int:
    if distance_m <= 0:
        return 0
    speed_mps = (speed_kmh * 1000.0) / 3600.0
    return int(math.ceil(distance_m / speed_mps))
