"""Port van lib/shared/utils/external-value-age.ts: leeftijd van waarden die via een actie binnenkomen."""
from __future__ import annotations

from typing import Any

from ..js_compat import js_is_finite_number


def is_external_value_fresh(timestamp: Any, now: float, ttl_ms: float) -> bool:
    """Een ontbrekend of ongeldig tijdstip telt als verouderd: de leeftijd van de waarde is onbekend."""
    if not js_is_finite_number(timestamp):
        return False
    return now - timestamp <= ttl_ms
