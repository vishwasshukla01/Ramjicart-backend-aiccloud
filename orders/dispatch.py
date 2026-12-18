"""Shared delivery distance and GPS freshness rules."""
import math
from datetime import timedelta

from django.utils import timezone

LIVE_LOCATION_MAX_AGE = timedelta(minutes=2)


def distance_km(latitude_a, longitude_a, latitude_b, longitude_b):
    latitude_a, longitude_a, latitude_b, longitude_b = (
        math.radians(float(value))
        for value in (latitude_a, longitude_a, latitude_b, longitude_b)
    )
    latitude_delta = latitude_b - latitude_a
    longitude_delta = longitude_b - longitude_a
    haversine = (
        math.sin(latitude_delta / 2) ** 2
        + math.cos(latitude_a)
        * math.cos(latitude_b)
        * math.sin(longitude_delta / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(min(1, haversine)))


def latest_delivery_location(profile):
    if (
        profile.latitude is None
        or profile.longitude is None
        or profile.location_updated_at is None
        or profile.location_updated_at < timezone.now() - LIVE_LOCATION_MAX_AGE
    ):
        return None
    return {
        "latitude": float(profile.latitude),
        "longitude": float(profile.longitude),
        "updatedAt": profile.location_updated_at.isoformat(),
    }
