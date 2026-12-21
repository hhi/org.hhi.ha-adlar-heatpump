"""Port van lib/shared/adaptive/indoor-staleness.ts.

Een binnensensor die gestopt is (lege batterij, een flow die de laatste waarde blijft sturen) toont zich als een
binnentemperatuur die niet verandert. Alleen een waarde die onwaarschijnlijk lang gelijk blijft, wordt niet vertrouwd.
"""
from __future__ import annotations

import math
from typing import Literal

INDOOR_UNCHANGED_WARN_HOURS = 12
"""Uren zonder wijziging waarna de gebruiker een melding krijgt."""
INDOOR_UNCHANGED_STALE_HOURS = 24
"""Uren zonder wijziging waarna regeling en leren de waarde niet meer gebruiken."""
STORE_KEY_INDOOR_CHANGED_AT = "external_indoor_temp_changed_at"
SKIP_REASON_INDOOR_UNCHANGED = "indoor_temperature_unchanged"

IndoorStaleness = Literal["fresh", "warn", "stale"]

_HOUR_MS = 60 * 60 * 1000


def classify_indoor_staleness(unchanged_ms: float | None) -> IndoorStaleness:
    if unchanged_ms is None or not math.isfinite(unchanged_ms):
        return "fresh"
    if unchanged_ms >= INDOOR_UNCHANGED_STALE_HOURS * _HOUR_MS:
        return "stale"
    if unchanged_ms >= INDOOR_UNCHANGED_WARN_HOURS * _HOUR_MS:
        return "warn"
    return "fresh"


def same_indoor_reading(previous: object, next_value: float) -> bool:
    """True als twee ontvangen binnentemperaturen als dezelfde meting tellen."""
    return (isinstance(previous, (int, float)) and not isinstance(previous, bool)
            and abs(previous - next_value) < 0.005)
