"""Delivery zones: rings around the venue's point (PQ-063, step 2; owner
2026-12-09, docs/architecture/DELIVERY.md).

The owner puts the venue's point on the map (``PartnerBotSettings
.delivery_origin_*``) and rings around it (``DeliveryZone``: up to N km —
the fee, free from a sum, minimum order and delivery time). The guest's
zone is the smallest ring holding their point, the distance taken in a
straight line; past the last ring there is no delivery. Only geometry and
the lookup are here; what it means for the order is
``remote_orders.delivery_price``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from apps.partners.models import DeliveryZone, PartnerBotSettings

EARTH_RADIUS_KM = 6371.0088


def distance_km(lat1, lon1, lat2, lon2) -> float:
    """The great-circle distance between two points (haversine)."""

    phi1, phi2 = math.radians(float(lat1)), math.radians(float(lat2))
    d_phi = phi2 - phi1
    d_lambda = math.radians(float(lon2) - float(lon1))
    a = (math.sin(d_phi / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, a)))


@dataclass(frozen=True)
class ZoneMatch:
    zone: DeliveryZone | None  # None — past the last ring, or nothing set up
    distance_km: float | None = None  # None — the venue's point is not set


def zones_of(settings: PartnerBotSettings) -> list[DeliveryZone]:
    return list(DeliveryZone.objects.filter(settings=settings).order_by("radius_km"))


def find_zone(settings: PartnerBotSettings, latitude, longitude) -> ZoneMatch:
    if settings.delivery_origin_latitude is None or settings.delivery_origin_longitude is None:
        return ZoneMatch(zone=None)
    distance = distance_km(
        settings.delivery_origin_latitude, settings.delivery_origin_longitude,
        latitude, longitude,
    )
    zone = next((zone for zone in zones_of(settings) if distance <= float(zone.radius_km)), None)
    return ZoneMatch(zone=zone, distance_km=distance)
