"""Port van lib/shared/utils/clear-sky.ts: de hoogste zonnestraling die op een plek en moment bij heldere hemel kan.

Begrenst straling uit andere bronnen. Een Flow kan een verkeerde of oude waarde leveren, zoals 500 W/m² bij zonsopkomst,
en het gebouwmodel zou daar een verkeerde zoninstraling van leren.
"""
from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Literal

_RAD = math.pi / 180
# Locatie van de instellingen zolang de gebruiker er geen heeft ingevuld (Amsterdam)
_DEFAULT_LAT, _DEFAULT_LON = 52.37, 4.90
_SOUTHERNMOST_LAT = 43
"""Het huis kan dan zuidelijker staan, waar de zon sterker is; dit is Zuid-Frankrijk."""
_CLOUD_MARGIN = 1.25
"""Lichte wolken naast de zon weerkaatsen extra licht: metingen komen tot een kwart boven de heldere hemel uit."""
_TWILIGHT_MARGIN = 25
"""Licht van de hemel rond zonsopkomst en zonsondergang (W/m²)."""
_DARK_ELEVATION_SIN = math.sin(-6 * _RAD)
_HOUR_ANGLE_MARGIN = 5
"""De zon loopt tot 16 minuten voor of achter op de klok; 5 graden is 20 minuten."""


def _sin_elevation(date: datetime, latitude: float, longitude: float) -> float:
    """Sinus van de zonshoogte, op zijn hoogst binnen 20 minuten van het gegeven moment."""
    date = date.astimezone(UTC)
    day_of_year = (date - datetime(date.year - 1, 12, 31, tzinfo=UTC)).total_seconds() / 86400
    declination = 23.45 * math.sin(((2 * math.pi) / 365) * (day_of_year - 81)) * _RAD
    solar_hour = (date.hour + date.minute / 60 + longitude / 15) % 24
    hour_angle = max(0, abs(solar_hour - 12) * 15 - _HOUR_ANGLE_MARGIN) * _RAD
    return (math.sin(latitude * _RAD) * math.sin(declination)
            + math.cos(latitude * _RAD) * math.cos(declination) * math.cos(hour_angle))


def max_horizontal_radiation(date: datetime, latitude: float, longitude: float) -> float:
    """Hoogste straling op een horizontaal vlak, zoals weerdiensten die melden (W/m²)."""
    sin = _sin_elevation(date, latitude, longitude)
    if sin <= _DARK_ELEVATION_SIN:
        return 0
    # Heldere hemel volgens Haurwitz
    clear_sky = 1098 * sin * math.exp(-0.057 / sin) if sin > 0 else 0
    return clear_sky * _CLOUD_MARGIN + _TWILIGHT_MARGIN


def max_tilted_radiation(date: datetime, latitude: float, longitude: float) -> float:
    """Hoogste straling op een vlak dat naar de zon staat; schuine panelen vangen in de winter tot drie keer zoveel."""
    sin = _sin_elevation(date, latitude, longitude)
    horizontal = max_horizontal_radiation(date, latitude, longitude)
    if sin <= 0:
        return horizontal
    # Meinel: direct zonlicht na de weg door de dampkring, plus het licht van de hemel
    direct = 1353 * 0.7 ** ((1 / max(sin, 0.03)) ** 0.678)
    return max(horizontal, direct * _CLOUD_MARGIN + 0.15 * horizontal + _TWILIGHT_MARGIN)


def limit_to_clear_sky(radiation: float, surface: Literal["horizontal", "tilted"], date: datetime,
                       latitude: float | None, longitude: float | None) -> float:
    """Straling (W/m²) begrenzen; ``horizontal`` voor weerdiensten, ``tilted`` voor straling uit zonnepanelen."""
    lat = _DEFAULT_LAT if latitude is None else latitude
    lon = _DEFAULT_LON if longitude is None else longitude
    if abs(lat - _DEFAULT_LAT) <= 0.005 and abs(lon - _DEFAULT_LON) <= 0.005:
        lat = _SOUTHERNMOST_LAT
    limit = max_tilted_radiation if surface == "tilted" else max_horizontal_radiation
    return min(radiation, limit(date, lat, lon))
