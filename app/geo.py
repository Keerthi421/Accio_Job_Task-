"""Distance and ETA arithmetic. Pure functions, no database."""
from math import asin, cos, radians, sin, sqrt

from pydantic import AliasChoices, BaseModel, Field

ROAD_FACTOR = 1.3          # roads are longer than a straight line
RIDER_SPEED_MPS = 20_000 / 3600   # 20 km/h, a cautious city average
PREP_SECONDS = 15 * 60     # typical cooking time
FIND_RIDER_SECONDS = 5 * 60       # allowance for a rider to be found and reach the restaurant


class Location(BaseModel):
    # Redis GEO cannot store latitudes beyond about 85 degrees.
    lat: float = Field(ge=-85, le=85, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "longitude"))


Point = tuple[float, float]  # (lat, lng)


def distance_m(a: Point, b: Point) -> float:
    """Great-circle distance in metres (haversine)."""
    lat1, lng1, lat2, lng2 = map(radians, (*a, *b))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lng2 - lng1) / 2) ** 2
    return 2 * 6_371_000 * asin(sqrt(h))


def travel_seconds(a: Point, b: Point) -> float:
    return distance_m(a, b) * ROAD_FACTOR / RIDER_SPEED_MPS


def eta_seconds(
    status: str, restaurant: Point, drop: Point | None, rider: Point | None, seconds_in_status: float
) -> int | None:
    """Estimated seconds until delivery, or None when there is nothing to base it on."""
    if status == "DELIVERED":
        return 0
    if status == "CANCELLED" or drop is None:
        return None
    if status == "PICKED_UP":
        return round(travel_seconds(rider, drop)) if rider else None
    last_leg = travel_seconds(restaurant, drop)
    if status == "READY" and rider:
        return round(travel_seconds(rider, restaurant) + last_leg)
    cooking = {"PLACED": PREP_SECONDS, "ACCEPTED": max(0, PREP_SECONDS - seconds_in_status)}
    return round(cooking.get(status, 0) + FIND_RIDER_SECONDS + last_leg)
