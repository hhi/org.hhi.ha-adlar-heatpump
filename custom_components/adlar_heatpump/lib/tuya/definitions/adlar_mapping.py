"""Port van lib/tuya/definitions/adlar-mapping.ts: Tuya-DPS-nummers naar Homey-capabilities.

De tabellen zelf staan in adlar_mapping_data.py (gegenereerd door tools/generate_tuya.py).
Let op de namen die Tuya bepaalt: DPS 11 `capacity_set` is de warmwatercurve, DPS 13 `countdown_set` de stookcurve.
"""
from __future__ import annotations

from typing import Any

from .adlar_mapping_data import (
    ADLAR_CAPABILITIES,
    ALL_ARRAYS_SWAPPED,
    ALL_CAPABILITIES,
    CAPABILITIES,
    CUSTOM_CAPABILITIES,
    DPS,
    DPS_SCALES,
    DPS_TO_CAPABILITIES,
)

__all__ = ["ADLAR_CAPABILITIES", "ALL_ARRAYS_SWAPPED", "ALL_CAPABILITIES", "CAPABILITIES", "CUSTOM_CAPABILITIES",
           "DPS", "DPS_SCALES", "DPS_TO_CAPABILITIES", "transform_dps_value"]


def transform_dps_value(dps_id: int, raw_value: Any) -> Any:
    """Ruwe DPS-waarde omzetten met de schaalfactor: waarde / 10^scale; niet-getallen ongewijzigd."""
    # typeof rawValue !== 'number': in Python is bool een int, maar in JavaScript geen number
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return raw_value
    scale = DPS_SCALES.get(dps_id)
    if scale is None:
        return raw_value
    return raw_value / 10 ** scale
